"""Local speech-to-text via faster-whisper."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import gc
import os

import numpy as np
import soundfile as sf
from faster_whisper import WhisperModel


@dataclass
class TranscriptResult:
    text: str


_model: WhisperModel | None = None
_model_name: str | None = None


def get_model(model_size: str = "base", device: str = "cpu") -> WhisperModel:
    global _model, _model_name
    key = f"{model_size}:{device}"
    if _model is None or _model_name != key:
        if _model is not None:
            _model = None
            gc.collect()
        compute_type = "int8" if device == "cpu" else "float16"
        # One model per process. Fewer threads so MKL does not ask for a huge workspace.
        threads = min(4, os.cpu_count() or 1)
        _model = WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type,
            cpu_threads=threads,
            num_workers=1,
        )
        _model_name = key
    return _model


def load_audio(audio_path: Path, target_sr: int = 16000) -> np.ndarray:
    """Load audio as mono float32 without PyAV (av / faster-whisper mismatch workaround)."""
    data, sr = sf.read(str(audio_path), always_2d=True, dtype="float32")
    mono = data.mean(axis=1)
    if sr != target_sr:
        # Linear resample is enough for speech; keeps dependency light.
        duration = len(mono) / float(sr)
        target_len = max(1, int(round(duration * target_sr)))
        mono = np.interp(
            np.linspace(0, len(mono) - 1, target_len),
            np.arange(len(mono)),
            mono,
        ).astype(np.float32)
    return mono.astype(np.float32, copy=False)


def transcribe(
    audio_path: Path,
    model_size: str = "base",
    language: str | None = "ja",
    device: str = "cpu",
    on_progress: Callable[[int], None] | None = None,
) -> TranscriptResult:
    model = get_model(model_size=model_size, device=device)
    audio = load_audio(Path(audio_path))
    if audio.size == 0:
        return TranscriptResult(text="")

    peak = float(np.max(np.abs(audio)))
    if peak < 1e-4:
        return TranscriptResult(text="")

    if on_progress:
        on_progress(0)
    duration = len(audio) / 16000
    segments_iter, _ = model.transcribe(
        audio,
        language=language,
        vad_filter=True,
        beam_size=1,
        condition_on_previous_text=False,
    )
    parts: list[str] = []
    for seg in segments_iter:
        if on_progress and duration > 0:
            on_progress(min(99, int(seg.end / duration * 100)))
        text = seg.text.strip()
        if text:
            parts.append(text)

    if on_progress:
        on_progress(100)
    return TranscriptResult(text="\n".join(parts).strip())
