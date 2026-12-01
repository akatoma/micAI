"""Audio device discovery helpers for Windows (mic + WASAPI loopback)."""

from __future__ import annotations

from dataclasses import dataclass

import sounddevice as sd

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # pragma: no cover - non-Windows or missing optional dependency
    pyaudio = None


@dataclass(frozen=True)
class AudioDevice:
    index: int
    name: str
    channels: int
    sample_rate: float


def refresh_portaudio() -> None:
    """Re-scan devices so newly connected headsets show up."""
    sd._terminate()
    sd._initialize()


def _hostapi_index(name: str) -> int | None:
    for i, api in enumerate(sd.query_hostapis()):
        if name.lower() in str(api["name"]).lower():
            return i
    return None


def list_input_devices() -> list[AudioDevice]:
    """Microphones from a single host API so each device is listed once.

    WDM-KS is skipped: it rejects callback streams on many laptop drivers.
    WASAPI is preferred because it exposes full device names; MME is the fallback.
    """
    hostapi = _hostapi_index("WASAPI")
    if hostapi is None:
        hostapi = _hostapi_index("MME")
    devices: list[AudioDevice] = []
    for index, info in enumerate(sd.query_devices()):
        if info["max_input_channels"] <= 0 or info["hostapi"] != hostapi:
            continue
        devices.append(
            AudioDevice(
                index=index,
                name=str(info["name"]),
                channels=int(info["max_input_channels"]),
                sample_rate=float(info["default_samplerate"]),
            )
        )
    return devices


def list_loopback_devices() -> list[AudioDevice]:
    """Playback devices that can be captured through WASAPI loopback.

    Indices are PyAudioWPatch indices, not sounddevice indices.
    """
    if pyaudio is None:
        return []
    pa = pyaudio.PyAudio()
    try:
        return [
            AudioDevice(
                index=int(info["index"]),
                name=str(info["name"]).replace(" [Loopback]", ""),
                channels=int(info["maxInputChannels"]),
                sample_rate=float(info["defaultSampleRate"]),
            )
            for info in pa.get_loopback_device_info_generator()
        ]
    finally:
        pa.terminate()


def loopback_available() -> bool:
    return pyaudio is not None
