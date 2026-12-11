"""Realtime audio recording for microphone and/or system loopback.

Each source is captured at its device's native sample rate (WASAPI rejects
16 kHz), then resampled to 16 kHz mono when the recording stops.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field
from math import gcd
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf
from scipy.signal import resample_poly

from .devices import loopback_install_message, pyaudio

TARGET_SR = 16000
# WASAPI loopback delivers no buffers while nothing is playing; gaps longer
# than this are filled with silence to keep the timeline aligned with the mic.
_GAP_FILL_SEC = 0.1
_LEVEL_WINDOW_SEC = 0.3


class _Track:
    """Thread-safe sample buffer for one source."""

    def __init__(self, rate: int, started: float, fill_gaps: bool) -> None:
        self.rate = rate
        self.started = started
        self.fill_gaps = fill_gaps
        self.chunks: list[np.ndarray] = []
        self.samples = 0
        self.level = 0.0
        self.level_at = 0.0
        self.peak = 0.0
        self.overflows = 0
        self.lock = threading.Lock()

    def push(self, mono: np.ndarray) -> None:
        now = time.monotonic()
        with self.lock:
            if self.fill_gaps:
                expected = int((now - self.started) * self.rate) - len(mono)
                gap = expected - self.samples
                if gap > self.rate * _GAP_FILL_SEC:
                    self.chunks.append(np.zeros(gap, dtype=np.float32))
                    self.samples += gap
            self.chunks.append(mono)
            self.samples += len(mono)
            if len(mono):
                peak = float(np.max(np.abs(mono)))
                if now - self.level_at > _LEVEL_WINDOW_SEC:
                    self.level = peak
                    self.level_at = now
                else:
                    self.level = max(self.level, peak)
                self.peak = max(self.peak, peak)

    def current_level(self) -> float:
        with self.lock:
            if time.monotonic() - self.level_at > 1.0:
                return 0.0
            return self.level

    def collect(self, duration: float) -> np.ndarray:
        with self.lock:
            audio = (
                np.concatenate(self.chunks) if self.chunks else np.zeros(0, dtype=np.float32)
            )
            self.chunks = []
        if self.fill_gaps:
            total = int(duration * self.rate)
            if len(audio) < total:
                audio = np.concatenate([audio, np.zeros(total - len(audio), dtype=np.float32)])
        if self.rate != TARGET_SR and audio.size:
            g = gcd(TARGET_SR, self.rate)
            audio = resample_poly(audio, TARGET_SR // g, self.rate // g).astype(np.float32)
        return audio


@dataclass
class RecordingSession:
    mode: str  # "mic" | "system" | "both"
    mic_device: int | None = None
    system_device: int | None = None
    started_at: float = field(default_factory=time.monotonic)
    _tracks: dict[str, _Track] = field(default_factory=dict)
    _sd_streams: list[sd.InputStream] = field(default_factory=list)
    _pa: object | None = None
    _pa_streams: list = field(default_factory=list)
    _active: bool = False
    _paused: bool = False
    _paused_at: float = 0.0
    _paused_total: float = 0.0

    @property
    def is_recording(self) -> bool:
        return self._active

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def elapsed_seconds(self) -> float:
        if not self._active:
            return 0.0
        now = self._paused_at if self._paused else time.monotonic()
        return max(0.0, now - self.started_at - self._paused_total)

    def levels(self) -> dict[str, float]:
        return {name: track.current_level() for name, track in self._tracks.items()}

    def peaks(self) -> dict[str, float]:
        return {name: track.peak for name, track in self._tracks.items()}

    def start(self) -> None:
        if self._active:
            raise RuntimeError("すでに録音中です")
        self.started_at = time.monotonic()
        try:
            if self.mode in ("mic", "both"):
                self._open_mic()
            if self.mode in ("system", "both"):
                self._open_system()
            for stream in self._sd_streams:
                stream.start()
            for stream in self._pa_streams:
                stream.start_stream()
        except Exception:
            self._close_streams()
            raise
        self._active = True

    def pause(self) -> None:
        if not self._active or self._paused:
            raise RuntimeError("一時停止できる収録がありません")
        self._paused = True
        self._paused_at = time.monotonic()
        for stream in self._sd_streams:
            stream.stop()
        for stream in self._pa_streams:
            stream.stop_stream()

    def resume(self) -> None:
        if not self._active or not self._paused:
            raise RuntimeError("再開できる収録がありません")
        paused_for = time.monotonic() - self._paused_at
        self._paused_total += paused_for
        for track in self._tracks.values():
            track.started += paused_for
        self._paused = False
        for stream in self._sd_streams:
            stream.start()
        for stream in self._pa_streams:
            stream.start_stream()

    def discard(self) -> None:
        self._active = False
        self._paused = False
        self._close_streams()
        self._tracks.clear()

    def _open_mic(self) -> None:
        self._open_input(
            self.mic_device if self.mic_device is not None else sd.default.device[0],
            track_name="mic",
            fill_gaps=False,
        )

    def _open_system(self) -> None:
        if sys.platform == "darwin":
            if self.system_device is None:
                raise RuntimeError(loopback_install_message())
            self._open_input(self.system_device, track_name="system", fill_gaps=True)
            return
        self._open_wasapi_loopback()

    def _open_input(self, device: int, *, track_name: str, fill_gaps: bool) -> None:
        info = sd.query_devices(device, "input")
        rate = int(info["default_samplerate"])
        channels = max(1, min(2, int(info["max_input_channels"])))
        track = _Track(rate, self.started_at, fill_gaps=fill_gaps)
        self._tracks[track_name] = track
        kind = "マイク" if track_name == "mic" else "システム音声"

        def callback(indata, frames, time_info, status):  # noqa: ARG001
            if status.input_overflow:
                track.overflows += 1
            mono = indata.mean(axis=1) if indata.ndim > 1 else indata[:, 0]
            track.push(mono.astype(np.float32, copy=True))

        try:
            stream = sd.InputStream(
                samplerate=rate,
                channels=channels,
                dtype="float32",
                device=device,
                callback=callback,
            )
        except sd.PortAudioError as exc:
            if sys.platform == "darwin":
                hint = "システム設定の「プライバシーとセキュリティ > マイク」で許可されているか確認してください。"
            else:
                hint = "Windows の「設定 > プライバシーとセキュリティ > マイク」で許可されているか確認してください。"
            raise RuntimeError(f"{kind}「{info['name']}」を開けませんでした（{exc}）。{hint}") from exc
        self._sd_streams.append(stream)

    def _open_wasapi_loopback(self) -> None:
        if pyaudio is None:
            raise RuntimeError(loopback_install_message())
        self._pa = pa = pyaudio.PyAudio()
        try:
            if self.system_device is None:
                info = pa.get_default_wasapi_loopback()
            else:
                info = pa.get_device_info_by_index(self.system_device)
        except (OSError, LookupError) as exc:
            raise RuntimeError(
                "システム音声の再生デバイスが見つかりません。デバイスを再読み込みしてください。"
            ) from exc
        if not info.get("isLoopbackDevice", False):
            raise RuntimeError(f"「{info['name']}」はループバック収録に対応していません。")

        channels = max(1, int(info["maxInputChannels"]))
        rate = int(info["defaultSampleRate"])
        track = _Track(rate, self.started_at, fill_gaps=True)
        self._tracks["system"] = track

        def callback(in_data, frame_count, time_info, status):  # noqa: ARG001
            data = np.frombuffer(in_data, dtype=np.float32)
            track.push(data.reshape(-1, channels).mean(axis=1).astype(np.float32))
            return (None, pyaudio.paContinue)

        try:
            stream = pa.open(
                format=pyaudio.paFloat32,
                channels=channels,
                rate=rate,
                input=True,
                input_device_index=int(info["index"]),
                frames_per_buffer=1024,
                stream_callback=callback,
                start=False,
            )
        except OSError as exc:
            raise RuntimeError(
                f"システム音声「{info['name']}」を開けませんでした（{exc}）。"
            ) from exc
        self._pa_streams.append(stream)

    def _close_streams(self) -> None:
        for stream in self._sd_streams:
            try:
                stream.stop()
            except Exception:
                pass
            stream.close()
        for stream in self._pa_streams:
            try:
                stream.stop_stream()
            except Exception:
                pass
            stream.close()
        self._sd_streams = []
        self._pa_streams = []
        if self._pa is not None:
            self._pa.terminate()
            self._pa = None

    def stop(self) -> tuple[np.ndarray, dict[str, float]]:
        """Return 16 kHz mono audio and the peak level of each source."""
        if not self._active:
            raise RuntimeError("録音していません")
        duration = self.elapsed_seconds
        self._active = False
        self._close_streams()

        tracks = [track.collect(duration) for track in self._tracks.values()]
        peaks = {name: track.peak for name, track in self._tracks.items()}
        tracks = [t for t in tracks if t.size]
        if not tracks:
            return np.zeros(0, dtype=np.float32), peaks
        length = max(len(t) for t in tracks)
        mixed = np.zeros(length, dtype=np.float32)
        for t in tracks:
            mixed[: len(t)] += t
        return np.clip(mixed, -1.0, 1.0), peaks


def save_wav(audio: np.ndarray, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if audio.size == 0:
        raise ValueError("録音データが空です。デバイスから音声が届きませんでした。")
    peak = float(np.max(np.abs(audio)))
    if peak > 0:
        # Cap the gain so near-silent recordings are not blown up into noise.
        audio = audio * min(0.95 / peak, 10.0)
    sf.write(str(path), audio, TARGET_SR)
    return path


_active_session: RecordingSession | None = None
_session_lock = threading.Lock()


def start_recording(
    mode: str,
    mic_device: int | None = None,
    system_device: int | None = None,
) -> RecordingSession:
    global _active_session
    with _session_lock:
        if _active_session and _active_session.is_recording:
            raise RuntimeError("別の録音が進行中です")
        session = RecordingSession(
            mode=mode,
            mic_device=mic_device,
            system_device=system_device,
        )
        session.start()
        _active_session = session
        return session


def stop_recording(output_path: Path) -> tuple[Path, float, dict[str, float]]:
    """Stop, save, and return (wav path, seconds, peak level per source)."""
    global _active_session
    with _session_lock:
        if _active_session is None or not _active_session.is_recording:
            raise RuntimeError("録音中ではありません")
        session = _active_session
        _active_session = None
        elapsed = session.elapsed_seconds
        audio, peaks = session.stop()
        path = save_wav(audio, output_path)
        return path, elapsed, peaks


def discard_recording() -> None:
    """Stop the current recording and throw the audio away."""
    global _active_session
    with _session_lock:
        session = _active_session
        _active_session = None
        if session is not None:
            session.discard()


def pause_recording() -> None:
    with _session_lock:
        if _active_session is None or not _active_session.is_recording:
            raise RuntimeError("収録中ではありません")
        _active_session.pause()


def resume_recording() -> None:
    with _session_lock:
        if _active_session is None or not _active_session.is_recording:
            raise RuntimeError("収録中ではありません")
        _active_session.resume()


def recording_status() -> dict:
    with _session_lock:
        session = _active_session
        if session is None or not session.is_recording:
            return {"recording": False, "elapsed": 0.0, "mode": None, "levels": {}, "peaks": {}, "paused": False}
        return {
            "recording": True,
            "elapsed": session.elapsed_seconds,
            "mode": session.mode,
            "levels": session.levels(),
            "peaks": session.peaks(),
            "paused": session.is_paused,
        }
