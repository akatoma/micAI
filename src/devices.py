"""Audio device discovery.

Windows records meeting audio with WASAPI loopback. macOS has no equivalent,
so meeting audio is an input from a virtual device such as BlackHole.
"""

from __future__ import annotations

import sys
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


def _preferred_input_hostapi() -> int | None:
    """One host API so each physical device is listed once."""
    for name in ("WASAPI", "Core Audio", "MME"):
        found = _hostapi_index(name)
        if found is not None:
            return found
    return None


def _is_virtual_audio(name: str) -> bool:
    lowered = name.lower()
    return any(token in lowered for token in ("blackhole", "soundflower", "background music"))


def _inputs(hostapi: int | None, *, virtual: bool | None) -> list[AudioDevice]:
    devices: list[AudioDevice] = []
    for index, info in enumerate(sd.query_devices()):
        if info["max_input_channels"] <= 0:
            continue
        if hostapi is not None and info["hostapi"] != hostapi:
            continue
        name = str(info["name"])
        if virtual is not None and _is_virtual_audio(name) != virtual:
            continue
        devices.append(
            AudioDevice(
                index=index,
                name=name,
                channels=int(info["max_input_channels"]),
                sample_rate=float(info["default_samplerate"]),
            )
        )
    return devices


def list_input_devices() -> list[AudioDevice]:
    """Microphones. Virtual meeting-audio devices are omitted on macOS."""
    virtual = False if sys.platform == "darwin" else None
    return _inputs(_preferred_input_hostapi(), virtual=virtual)


def list_loopback_devices() -> list[AudioDevice]:
    """Meeting-audio devices.

    On Windows the indices belong to PyAudioWPatch, not sounddevice.
    On macOS they are Core Audio inputs from BlackHole or a similar driver.
    """
    if sys.platform == "darwin":
        return _inputs(_preferred_input_hostapi(), virtual=True)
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
    if sys.platform == "darwin":
        return True
    return pyaudio is not None


def loopback_install_message() -> str:
    if sys.platform == "darwin":
        return (
            "Mac で会議の音声を録るには BlackHole を入れて、"
            "会議アプリの出力先を BlackHole にしてください。"
        )
    return "システム音声の収録に必要な PyAudioWPatch がインストールされていません。"
