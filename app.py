"""micAI - local meeting recorder → transcript → Markdown minutes."""

from __future__ import annotations

import html
import inspect
import math
import re
import shutil
import sys
import threading
from datetime import datetime
from pathlib import Path

import gradio as gr


def _kwargs(fn, **kwargs):
    """渡せる引数だけ残す（Gradio 4 / 5 / 6 の差を吸収）。"""
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}

from src.devices import (
    list_input_devices,
    list_loopback_devices,
    loopback_available,
    loopback_install_message,
    refresh_portaudio,
)
from src.recorder import (
    discard_recording,
    pause_recording,
    recording_status,
    resume_recording,
    start_recording,
    stop_recording,
)
from src.summarizer import format_minutes_markdown, save_markdown, summarize_to_markdown
from src.theme import CSS, build_theme
from src.transcriber import transcribe

ROOT = Path(__file__).resolve().parent
RECORDINGS_DIR = ROOT / "recordings"
SUMMARIES_DIR = ROOT / "summaries"
RECORDINGS_DIR.mkdir(exist_ok=True)
SUMMARIES_DIR.mkdir(exist_ok=True)

MODE_LABELS = {
    "対面の会議": "mic",
    "オンライン会議": "system",
    "ハイブリッド": "both",
}
SOURCE_JA = {
    "mic": "対面マイク",
    "system": "Meet/Zoom システム音声",
    "both": "マイク＋システム音声",
}
TRACK_JA = {"mic": "マイク", "system": "システム音声"}
DEFAULT_MIC = "既定のマイク"
DEFAULT_SPEAKER = "既定の再生デバイス"
WHISPER_MODELS = ["base(標準)", "small(高精度)", "medium(最高精度)"]
LANGUAGES = [("日本語", "ja"), ("英語", "en"), ("自動判定", "auto")]
# Peak below this for the first seconds means the device delivers no sound.
SILENT_PEAK = 0.003


# ---------------------------------------------------------------- devices


def _mic_choices() -> list[str]:
    return [DEFAULT_MIC] + [f"{d.name} [#{d.index}]" for d in list_input_devices()]


def _system_choices() -> list[str]:
    return [DEFAULT_SPEAKER] + [f"{d.name} [#{d.index}]" for d in list_loopback_devices()]


def _parse_device_index(label: str | None) -> int | None:
    match = re.search(r"\[#(\d+)\]$", label or "")
    return int(match.group(1)) if match else None


# ---------------------------------------------------------------- HTML parts

_ICONS = {
    "info": '<circle cx="12" cy="12" r="10"/><path d="M12 11v6M12 7.5v.5" stroke="#fff" stroke-width="2.2" stroke-linecap="round"/>',
    "success": '<circle cx="12" cy="12" r="10"/><path d="m7.5 12.5 3 3 6-6.5" fill="none" stroke="#fff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>',
    "warning": '<path d="M12 2.5 22.5 21h-21z"/><path d="M12 9.5v5M12 17.5v.5" stroke="#fff" stroke-width="2.2" stroke-linecap="round"/>',
    "error": '<circle cx="12" cy="12" r="10"/><path d="m8.5 8.5 7 7m0-7-7 7" stroke="#fff" stroke-width="2.2" stroke-linecap="round"/>',
}
_NOTICE_TITLES = {"info": "お知らせ", "success": "完了", "warning": "確認してください", "error": "エラー"}


def notice(message: str, kind: str = "info", title: str | None = None) -> str:
    """DADS notification banner. kind is info, success, warning, or error."""
    role = "alert" if kind == "error" else "status"
    return (
        f'<div class="notice" data-type="{kind}" role="{role}">'
        f'<svg class="notice-icon" viewBox="0 0 24 24" aria-hidden="true">{_ICONS[kind]}</svg>'
        f'<div class="notice-body"><p class="notice-title">{html.escape(title or _NOTICE_TITLES[kind])}</p>'
        f'<p class="notice-text">{html.escape(message)}</p></div></div>'
    )


def saved_notice(md_path: Path, provider: str) -> str:
    return notice(
        f"「{md_path.name}」として保存しました。", "success", "議事録を作成しました"
    )


def _clock(seconds: float) -> str:
    total = int(seconds)
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _meter(name: str, level: float) -> str:
    db = 20 * math.log10(level) if level > 0 else -60.0
    pct = int(max(0.0, min(1.0, (db + 60) / 60)) * 100)
    label = TRACK_JA.get(name, name)
    return (
        f'<div class="meter"><span class="meter-label">{label}</span>'
        f'<span class="meter-track" role="meter" aria-label="{label}の入力レベル" '
        f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{pct}">'
        f'<span class="meter-fill" style="width:{pct}%"></span></span></div>'
    )


_PANEL_STATES = {
    "idle": "待機中",
    "recording": "収録中",
    "processing": "議事録を作成中",
    "paused": "一時停止",
    "done": "収録完了",
}


def panel(state: str, seconds: float = 0.0, levels: dict[str, float] | None = None) -> str:
    meters = "".join(_meter(k, v) for k, v in (levels or {}).items())
    return (
        f'<div class="rec-panel" data-state="{state}">'
        f'<p class="rec-state"><span class="rec-dot" aria-hidden="true"></span>{_PANEL_STATES[state]}</p>'
        f'<p class="rec-clock" aria-label="経過時間 {_clock(seconds)}">{_clock(seconds)}</p>'
        f'<div class="meters">{meters}</div></div>'
    )


def header() -> str:
    return """
<header class="app-header">
  <div class="brand">
    <span class="brand-mark" aria-hidden="true">
      <svg viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>
    </span>
    <div>
      <p class="brand-name">micAI</p>
      <p class="brand-sub">議事録作成システム</p>
    </div>
  </div>
</header>
"""


def _html(value: str = "", **kwargs) -> gr.HTML:
    # apply_default_css / padding は Gradio 6 以降。古い版では無視する
    return gr.HTML(
        **_kwargs(
            gr.HTML.__init__,
            value=value,
            elem_classes=["plain"],
            apply_default_css=False,
            padding=False,
            container=False,
            **kwargs,
        )
    )


def _markdown(**kwargs) -> gr.Markdown:
    # Gradio 4 は buttons= がなく show_copy_button= を使う
    params = inspect.signature(gr.Markdown.__init__).parameters
    if "buttons" not in params and kwargs.pop("buttons", None) == ["copy"]:
        kwargs["show_copy_button"] = True
    return gr.Markdown(**_kwargs(gr.Markdown.__init__, **kwargs))


def _step(number: int, title: str, lead: str | None = None) -> gr.HTML:
    lead_html = f'<p class="step-lead">{html.escape(lead)}</p>' if lead else ""
    return _html(
        f'<div class="step-head"><span class="step-num" aria-hidden="true">{number}</span>'
        f'<div><h2 class="step-title"><span class="visually-hidden">ステップ{number}　</span>'
        f"{html.escape(title)}</h2>{lead_html}</div></div>"
    )


def _heading(text: str, lead: str | None = None) -> gr.HTML:
    lead_html = f'<p class="section-lead">{html.escape(lead)}</p>' if lead else ""
    return _html(f'<h2 class="section-heading">{html.escape(text)}</h2>{lead_html}')


# ---------------------------------------------------------------- helpers


def job(label: str, pct: int | None) -> str:
    """Progress bar. pct is None while the amount of work is still unknown."""
    if pct is None:
        fill = '<span class="job-fill job-indeterminate"></span>'
        now = 0
        figure = ""
    else:
        pct = max(0, min(100, pct))
        fill = f'<span class="job-fill" style="width:{pct}%"></span>'
        now = pct
        figure = f'<span class="job-pct">{pct}%</span>'
    return (
        f'<div class="job" role="progressbar" aria-valuemin="0" aria-valuemax="100" '
        f'aria-valuenow="{now}" aria-label="{html.escape(label)}">'
        f'<p class="job-label">{html.escape(label)}</p>'
        f'<span class="job-track">{fill}</span>{figure}</div>'
    )


def _track(work):
    """Run work(on_progress) on a thread. Returns (thread, pct state, result box)."""
    state: dict[str, int | None] = {"pct": None}
    box: dict = {}

    def run() -> None:
        try:
            box["result"] = work(lambda pct: state.__setitem__("pct", pct))
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, state, box


def _download(label: str) -> gr.DownloadButton:
    return gr.DownloadButton(
        label,
        value=None,
        interactive=False,
        variant="secondary",
        elem_classes=["dl"],
    )


def _ready(path: Path | str | None):
    if not path:
        return gr.update(value=None, interactive=False)
    return gr.update(value=str(path), interactive=True)


def transcript_view(text: str) -> str:
    """Plain transcript as Markdown so it gets the same copy button as the minutes."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n\n".join(lines)


def _meeting_stem(title: str | None, fallback: str = "meeting") -> str:
    """Use the meeting name alone. Add a date only when the name was left empty."""
    named = (title or "").strip()
    if not named:
        return f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{_safe_title(fallback)}"
    base = _safe_title(named)
    stem = base
    number = 2
    while (SUMMARIES_DIR / f"{stem}.md").exists() or (SUMMARIES_DIR / f"{stem}.txt").exists() or any(
        RECORDINGS_DIR.glob(stem + ".*")
    ):
        stem = f"{base}_{number}"
        number += 1
    return stem


class _Cancelled(Exception):
    """The user stopped a transcription or summary before it finished."""


_record_cancel = threading.Event()
_upload_cancel = threading.Event()
_history_cancel = threading.Event()


def _safe_title(title: str | None, fallback: str = "meeting") -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", (title or fallback).strip()) or "meeting"


def _language(value: str) -> str | None:
    return None if value == "auto" else value


def _whisper_size(label: str) -> str:
    return label.split("(")[0].strip()


def _mic_silent_message() -> str:
    if sys.platform == "darwin":
        where = "システム設定の「プライバシーとセキュリティ > マイク」"
    else:
        where = "Windows の「設定 > プライバシーとセキュリティ > マイク」"
    return f"マイクから音声が届いていません。{where}でアクセスが許可されているか、正しいマイクを選んでいるか確認してください。"


def _system_silent_message() -> str:
    if sys.platform == "darwin":
        return (
            "まだ会議の音声を受信していません。会議アプリの出力先が BlackHole になっているか、"
            "選んだ装置が合っているか確認してください。"
        )
    return (
        "まだシステム音声を受信していません。会議の音声がこの PC で再生されているか、"
        "再生デバイスの選択が正しいか確認してください。"
    )


def _history_choices() -> list[tuple[str, str]]:
    """One entry per meeting, even after some of its files have been deleted."""
    stems: dict[str, float] = {}
    for folder in (SUMMARIES_DIR, RECORDINGS_DIR):
        for path in folder.iterdir():
            if not path.is_file() or path.suffix.lower() not in {".md", ".txt", ".wav", ".mp3", ".m4a", ".flac", ".ogg", ".webm"}:
                continue
            if path.parent == SUMMARIES_DIR and path.suffix.lower() not in {".md", ".txt"}:
                continue
            stems[path.stem] = max(stems.get(path.stem, 0), path.stat().st_mtime)
    choices = []
    for stem, modified in sorted(stems.items(), key=lambda item: item[1], reverse=True):
        stamp = datetime.fromtimestamp(modified).strftime("%Y/%m/%d %H:%M")
        name = re.sub(r"^\d{8}_\d{6}_", "", stem)
        choices.append((f"{stamp}　{name}", stem))
    return choices


# ---------------------------------------------------------------- recording tab


def on_mode_change(mode_label: str):
    mode = MODE_LABELS[mode_label]
    return (
        gr.update(visible=mode in ("mic", "both")),
        gr.update(visible=mode in ("system", "both")),
    )


def refresh_devices():
    if recording_status()["recording"]:
        raise gr.Error("収録中はデバイスを再読み込みできません。")
    refresh_portaudio()
    mics = _mic_choices()
    systems = _system_choices()
    return (
        gr.update(choices=mics, value=mics[0]),
        gr.update(choices=systems, value=systems[0]),
        notice(
            f"マイク {len(mics) - 1} 件、システム音声 {len(systems) - 1} 件を検出しました。", "info"
        ),
    )


def _recording_ui(seconds: float, levels: dict[str, float], message: str, title: str, *, paused: bool = False) -> dict:
    """Screen state while a recording is running (stop button shown, settings locked)."""
    locked = gr.update(interactive=False)
    return {
        start_btn: gr.update(visible=False),
        rec_side: gr.update(visible=True),
        pause_btn: gr.update(value="再開" if paused else "一時停止"),
        rec_panel: panel("paused" if paused else "recording", seconds, levels),
        status: notice(message, "info", title),
        results: gr.update(visible=False),
        progress: gr.update(visible=False),
        **{c: locked for c in settings},
    }


def on_load():
    """A recording keeps running on the server after the page is closed or reloaded."""
    st = recording_status()
    if not st["recording"]:
        return {rec_panel: gr.skip()}
    return _recording_ui(
        st["elapsed"],
        st["levels"],
        "画面を開く前から収録が続いています。終わったら「停止して議事録を作成」を押してください。",
        "一時停止中です" if st["paused"] else "収録中です",
        paused=st["paused"],
    )


def on_start(mode_label: str, mic_label: str, system_label: str):
    st = recording_status()
    if st["recording"]:
        return _recording_ui(
            st["elapsed"],
            st["levels"],
            "すでに収録しています。終わったら「停止して議事録を作成」を押してください。",
            "一時停止中です" if st["paused"] else "収録中です",
            paused=st["paused"],
        )
    mode = MODE_LABELS[mode_label]
    if mode in ("system", "both") and not loopback_available():
        raise gr.Error(loopback_install_message())
    try:
        start_recording(
            mode=mode,
            mic_device=_parse_device_index(mic_label),
            system_device=_parse_device_index(system_label),
        )
    except Exception as exc:  # noqa: BLE001
        return {
            status: notice(str(exc), "error", "収録を開始できませんでした"),
        }
    return _recording_ui(
        0.0,
        {},
        "会議が終わったら「停止して議事録を作成」を押してください。",
        "収録しています",
    )


def on_pause():
    st = recording_status()
    if not st["recording"]:
        return {status: notice("収録中ではありません。", "warning")}
    try:
        if st["paused"]:
            resume_recording()
            message, title, paused = "収録を再開しました。", "収録しています", False
        else:
            pause_recording()
            message, title, paused = "収録を一時停止しました。再開するまで音声は録りません。", "一時停止中です", True
    except Exception as exc:  # noqa: BLE001
        return {status: notice(str(exc), "error", "一時停止できませんでした")}
    st = recording_status()
    return _recording_ui(st["elapsed"], st["levels"], message, title, paused=paused)


def on_cancel_recording():
    discard_recording()
    unlocked = gr.update(interactive=True)
    return {
        start_btn: gr.update(visible=True, interactive=True),
        rec_side: gr.update(visible=False),
        pause_btn: gr.update(value="一時停止"),
        rec_panel: panel("idle"),
        status: notice("収録を取り消しました。音声は保存していません。", "info", "取り消しました"),
        **{c: unlocked for c in settings},
    }


def on_cancel_job(kind: str):
    {
        "record": _record_cancel,
        "upload": _upload_cancel,
        "history": _history_cancel,
    }[kind].set()
    return notice("キャンセルしています。いまの処理が区切りまで進んだら止まります。", "warning", "キャンセル")


def _summary_failed_notice(exc: BaseException) -> str:
    return notice(
        f"{exc} 「保存済みの議事録」タブで、残っている文字起こしから議事録だけ作り直せます。",
        "error",
        "要約に失敗しました",
    )


def _title_from_stem(stem: str) -> str:
    return re.sub(r"^\d{8}_\d{6}_", "", stem) or stem


def on_tick():
    st = recording_status()
    if not st["recording"]:
        return {rec_panel: gr.skip(), status: gr.skip()}
    state = "paused" if st["paused"] else "recording"
    out = {rec_panel: panel(state, st["elapsed"], st["levels"])}
    if st["paused"] or st["elapsed"] < 5:
        return out
    silent = [TRACK_JA[k] for k, v in st["peaks"].items() if v < SILENT_PEAK]
    if "マイク" in silent:
        out[status] = notice(_mic_silent_message(), "warning", "マイクが無音です")
    elif silent:
        out[status] = notice(_system_silent_message(), "warning", "システム音声が無音です")
    return out


def on_stop(title: str, mode_label: str, whisper_model: str, language: str):
    _record_cancel.clear()
    unlocked = gr.update(interactive=True)
    idle = {
        start_btn: gr.update(visible=True),
        rec_side: gr.update(visible=False),
        pause_btn: gr.update(value="一時停止"),
        cancel_job_btn: gr.update(visible=True),
        **{c: unlocked for c in settings},
    }
    stem = _meeting_stem(title)
    wav_path = RECORDINGS_DIR / f"{stem}.wav"
    try:
        path, elapsed, peaks = stop_recording(wav_path)
    except Exception as exc:  # noqa: BLE001
        yield {
            **idle,
            cancel_job_btn: gr.update(visible=False),
            rec_panel: panel("idle"),
            status: notice(str(exc), "error", "録音を保存できませんでした"),
        }
        return

    yield {
        **idle,
        rec_panel: panel("processing", elapsed),
        status: notice(
            "文字起こしをしています。このまま次の収録を始められます。初回はモデルの準備に数分かかることがあります。",
            "info",
            "処理中",
        ),
        results: gr.update(visible=True),
        progress: gr.update(visible=True, value=job("文字起こしをしています", None)),
        minutes_md: "",
        transcript_out: "",
        wav_dl: _ready(path),
        md_dl: _ready(None),
        txt_dl: _ready(None),
    }

    def idle_controls() -> dict:
        """Do not overwrite the record buttons while the next recording is already running."""
        if recording_status()["recording"]:
            return {"progress": gr.update(visible=False)}
        return {
            start_btn: gr.update(visible=True, interactive=True),
            rec_side: gr.update(visible=False),
            pause_btn: gr.update(value="一時停止"),
            cancel_job_btn: gr.update(visible=False),
            rec_panel: panel("done", elapsed),
            progress: gr.update(visible=False),
        }

    def processing_status(message: str, title: str) -> dict:
        if recording_status()["recording"]:
            return {}
        return {status: notice(message, "info", title)}
    if all(v < SILENT_PEAK for v in peaks.values()):
        yield {
            **idle_controls(),
            status: notice(
                "録音は保存しましたが、音声がほぼ無音でした。デバイスの選択とマイクの許可を確認してください。",
                "warning",
                "音声が記録されていません",
            ),
        }
        return

    def checked(progress):
        def report(pct: int) -> None:
            if _record_cancel.is_set():
                raise _Cancelled()
            progress(pct)
        return report

    thread, state, box = _track(
        lambda progress: transcribe(
            path,
            model_size=_whisper_size(whisper_model),
            language=_language(language),
            on_progress=checked(progress),
        )
    )
    while thread.is_alive() and not _record_cancel.is_set():
        yield {
            progress: gr.update(visible=True, value=job("文字起こしをしています", state["pct"])),
            **processing_status("文字起こしをしています。このまま次の収録を始められます。", "処理中"),
        }
        thread.join(0.4)
    if _record_cancel.is_set() or isinstance(box.get("error"), _Cancelled):
        yield {
            **idle_controls(),
            status: notice("文字起こしをキャンセルしました。録音ファイルは残しています。", "info", "キャンセルしました"),
        }
        return
    if "error" in box:
        yield {**idle_controls(), status: notice(str(box["error"]), "error", "文字起こしに失敗しました")}
        return
    result = box["result"]

    if not result.text:
        yield {
            **idle_controls(),
            status: notice("音声から発話を検出できませんでした。", "warning", "発話がありません"),
        }
        return

    txt_path = SUMMARIES_DIR / f"{stem}.txt"
    txt_path.write_text(result.text, encoding="utf-8")
    yield {
        transcript_out: transcript_view(result.text),
        txt_dl: _ready(txt_path),
        **processing_status("議事録を作成しています。このまま次の収録を始められます。", "処理中"),
        progress: gr.update(visible=True, value=job("議事録を作成しています", 0)),
    }

    thread, state, box = _track(
        lambda progress: summarize_to_markdown(
            result.text,
            meeting_title=title or None,
            source_label=SOURCE_JA[MODE_LABELS[mode_label]],
            duration_sec=elapsed,
            on_progress=checked(progress),
        )
    )
    while thread.is_alive() and not _record_cancel.is_set():
        yield {
            progress: gr.update(visible=True, value=job("議事録を作成しています", state["pct"])),
            **processing_status("議事録を作成しています。このまま次の収録を始められます。", "処理中"),
        }
        thread.join(0.4)
    if _record_cancel.is_set() or isinstance(box.get("error"), _Cancelled):
        yield {
            **idle_controls(),
            status: notice("議事録の作成をキャンセルしました。文字起こしは残しています。", "info", "キャンセルしました"),
        }
        return
    if "error" in box:
        yield {**idle_controls(), status: _summary_failed_notice(box["error"])}
        return
    markdown, provider = box["result"]

    md_path = SUMMARIES_DIR / f"{stem}.md"
    save_markdown(markdown, md_path)
    yield {
        **idle_controls(),
        status: saved_notice(md_path, provider),
        minutes_md: markdown,
        md_dl: _ready(md_path),
    }


# ---------------------------------------------------------------- upload tab


def process_upload(audio_file, title: str, whisper_model: str, language: str):
    if audio_file is None:
        yield {up_status: notice("音声ファイルを選択してください。", "error", "ファイルがありません")}
        return
    _upload_cancel.clear()

    path = Path(audio_file)
    busy = gr.update(interactive=False)
    yield {
        run_btn: busy,
        up_cancel_btn: gr.update(visible=True),
        up_status: notice(
            "文字起こしをしています。初回はモデルのダウンロードに数分かかることがあります。",
            "info",
            "処理中",
        ),
        up_results: gr.update(visible=True),
        up_progress: gr.update(visible=True, value=job("文字起こしをしています", None)),
        up_minutes: "",
        up_transcript: "",
        up_wav_dl: _ready(path),
        up_md_dl: _ready(None),
        up_txt_dl: _ready(None),
    }
    ready = gr.update(interactive=True)
    finished = {run_btn: ready, up_cancel_btn: gr.update(visible=False), up_progress: gr.update(visible=False)}

    def checked(progress):
        def report(pct: int) -> None:
            if _upload_cancel.is_set():
                raise _Cancelled()
            progress(pct)
        return report

    thread, state, box = _track(
        lambda progress: transcribe(
            path,
            model_size=_whisper_size(whisper_model),
            language=_language(language),
            on_progress=checked(progress),
        )
    )
    while thread.is_alive() and not _upload_cancel.is_set():
        yield {up_progress: gr.update(visible=True, value=job("文字起こしをしています", state["pct"]))}
        thread.join(0.4)
    if _upload_cancel.is_set() or isinstance(box.get("error"), _Cancelled):
        yield {**finished, up_status: notice("文字起こしをキャンセルしました。", "info", "キャンセルしました")}
        return
    if "error" in box:
        yield {**finished, up_status: notice(str(box["error"]), "error", "文字起こしに失敗しました")}
        return
    result = box["result"]
    if not result.text:
        yield {
            **finished,
            up_status: notice("音声から発話を検出できませんでした。", "warning", "発話がありません"),
        }
        return

    stem = _meeting_stem(title, path.stem)
    suffix = path.suffix.lower() or ".wav"
    saved_audio = RECORDINGS_DIR / f"{stem}{suffix}"
    if saved_audio.resolve() != path.resolve():
        shutil.copyfile(path, saved_audio)
    txt_path = SUMMARIES_DIR / f"{stem}.txt"
    txt_path.write_text(result.text, encoding="utf-8")
    yield {
        up_transcript: transcript_view(result.text),
        up_wav_dl: _ready(saved_audio),
        up_txt_dl: _ready(txt_path),
        up_status: notice("議事録を作成しています。", "info", "処理中"),
        up_progress: gr.update(visible=True, value=job("議事録を作成しています", 0)),
    }
    thread, state, box = _track(
        lambda progress: summarize_to_markdown(
            result.text,
            meeting_title=title or path.stem,
            source_label="アップロード音声",
            on_progress=checked(progress),
        )
    )
    while thread.is_alive() and not _upload_cancel.is_set():
        yield {up_progress: gr.update(visible=True, value=job("議事録を作成しています", state["pct"]))}
        thread.join(0.4)
    if _upload_cancel.is_set() or isinstance(box.get("error"), _Cancelled):
        yield {**finished, up_status: notice("議事録の作成をキャンセルしました。文字起こしは残しています。", "info", "キャンセルしました")}
        return
    if "error" in box:
        yield {**finished, up_status: _summary_failed_notice(box["error"])}
        return
    markdown, provider = box["result"]

    md_path = SUMMARIES_DIR / f"{stem}.md"
    save_markdown(markdown, md_path)
    yield {
        **finished,
        up_status: saved_notice(md_path, provider),
        up_minutes: markdown,
        up_md_dl: _ready(md_path),
    }


# ---------------------------------------------------------------- history tab


def _session_stem(value: str | None) -> str | None:
    """Meeting id from the dropdown. Rejects anything that is not a plain file name."""
    if not value or value != Path(value).name or value in {".", ".."}:
        return None
    return value


def _session_files(stem: str) -> dict[str, list[Path]]:
    md = SUMMARIES_DIR / f"{stem}.md"
    txt = SUMMARIES_DIR / f"{stem}.txt"
    audio = [
        path
        for path in RECORDINGS_DIR.glob(stem + ".*")
        if path.is_file() and path.stem == stem
    ]
    return {
        "minutes": [md] if md.is_file() else [],
        "transcript": [txt] if txt.is_file() else [],
        "audio": audio,
    }


def _remake_minutes_label(has_minutes: bool) -> str:
    return "議事録を作り直す" if has_minutes else "議事録を作成"


def _remake_transcript_label(has_transcript: bool) -> str:
    return "文字起こしと議事録を作り直す" if has_transcript else "文字起こしと議事録を作成"


def _history_action_buttons(stem: str | None, panel: str = "minutes"):
    files = _session_files(stem) if stem else {"minutes": [], "transcript": [], "audio": []}
    has_minutes = bool(files["minutes"])
    has_transcript = bool(files["transcript"])
    has_audio = bool(files["audio"])
    on_minutes = panel != "transcript"
    return (
        gr.update(
            value=_remake_minutes_label(has_minutes),
            interactive=has_transcript,
            visible=on_minutes,
        ),
        gr.update(
            value=_remake_transcript_label(has_transcript),
            interactive=has_audio,
            visible=not on_minutes,
        ),
    )


def _history_view(stem: str | None, panel: str = "minutes"):
    empty_buttons = (
        gr.update(interactive=False),
        gr.update(interactive=False),
        gr.update(interactive=False),
        gr.update(interactive=False),
    )
    if not stem:
        return (
            "保存済みの議事録はまだありません。",
            "",
            _ready(None),
            _ready(None),
            _ready(None),
            *_history_action_buttons(None, panel),
            *empty_buttons,
        )
    files = _session_files(stem)
    has_minutes = bool(files["minutes"])
    has_transcript = bool(files["transcript"])
    has_audio = bool(files["audio"])
    if has_minutes:
        minutes_path = files["minutes"][0]
        raw_minutes = minutes_path.read_text(encoding="utf-8")
        minutes = format_minutes_markdown(raw_minutes)
        if minutes != raw_minutes:
            minutes_path.write_text(minutes, encoding="utf-8")
    elif has_transcript:
        minutes = "議事録はまだありません。「議事録を作成」で文字起こしから作れます。"
    elif has_audio:
        minutes = "議事録はまだありません。「文字起こし」タブから音声をもとに作成できます。"
    else:
        minutes = "議事録ファイルは削除されています。"
    if has_transcript:
        transcript = transcript_view(files["transcript"][0].read_text(encoding="utf-8"))
    elif has_audio:
        transcript = "文字起こしはまだありません。「文字起こしと議事録を作成」で音声から作れます。"
    else:
        transcript = "文字起こしファイルは削除されています。"
    return (
        minutes,
        transcript,
        _ready(files["audio"][0] if files["audio"] else None),
        _ready(files["minutes"][0] if files["minutes"] else None),
        _ready(files["transcript"][0] if files["transcript"] else None),
        *_history_action_buttons(stem, panel),
        gr.update(interactive=has_audio),
        gr.update(interactive=has_minutes),
        gr.update(interactive=has_transcript),
        gr.update(interactive=any(files.values())),
    )


def refresh_history(prefer: str | None = None, panel: str = "minutes"):
    choices = _history_choices()
    stems = [value for _, value in choices]
    selected = prefer if prefer in stems else (stems[0] if stems else None)
    return (
        gr.update(choices=choices, value=selected),
        *_history_view(selected, panel),
        gr.update(visible=(panel == "transcript")),
        panel,
    )


def open_history(stem: str | None, panel: str = "minutes"):
    return (
        *_history_view(_session_stem(stem), panel),
        gr.update(visible=(panel == "transcript")),
        panel,
    )


def select_history_panel(panel: str, stem: str | None):
    show_settings = panel == "transcript"
    return (
        *_history_action_buttons(_session_stem(stem), panel),
        gr.update(visible=show_settings),
        panel,
    )


def _history_job_restored(stem: str, panel: str = "minutes") -> dict:
    view = _history_view(stem, panel)
    return {
        history_minutes_btn: view[5],
        history_transcript_btn: view[6],
        history_cancel_btn: gr.update(visible=False),
        history_progress: gr.update(visible=False),
        history: gr.update(interactive=True),
        history_refresh: gr.update(interactive=True),
        history_transcribe_settings: gr.update(visible=(panel == "transcript")),
        history_model: gr.update(interactive=True),
        history_lang: gr.update(interactive=True),
        history_md: view[0],
        history_tx: view[1],
        history_wav: view[2],
        history_file: view[3],
        history_txt: view[4],
        del_wav: view[7],
        del_md: view[8],
        del_txt: view[9],
        del_all: view[10],
        history_panel: panel,
    }


def _history_busy(panel: str) -> dict:
    return {
        history_minutes_btn: gr.update(interactive=False, visible=(panel != "transcript")),
        history_transcript_btn: gr.update(interactive=False, visible=(panel == "transcript")),
        history_cancel_btn: gr.update(visible=True),
        history: gr.update(interactive=False),
        history_refresh: gr.update(interactive=False),
        history_transcribe_settings: gr.update(visible=(panel == "transcript")),
        history_model: gr.update(interactive=False),
        history_lang: gr.update(interactive=False),
        del_wav: gr.update(interactive=False),
        del_md: gr.update(interactive=False),
        del_txt: gr.update(interactive=False),
        del_all: gr.update(interactive=False),
    }


def _history_checked(progress):
    def report(pct: int) -> None:
        if _history_cancel.is_set():
            raise _Cancelled()
        progress(pct)

    return report


def remake_minutes(stem: str | None, panel: str = "minutes"):
    """Build or rebuild Markdown minutes from a saved transcript only."""
    stem = _session_stem(stem)
    panel = panel or "minutes"
    if stem is None:
        yield {
            history_minutes_btn: gr.update(interactive=False),
            history_cancel_btn: gr.update(visible=False),
            history_progress: gr.update(visible=False),
            history_status: notice("議事録を作る回が選ばれていません。", "warning"),
        }
        return
    files = _session_files(stem)
    if not files["transcript"]:
        yield {
            **_history_job_restored(stem, panel),
            history_status: notice(
                "文字起こしがありません。「文字起こし」タブから音声をもとに作成してください。",
                "warning",
                "文字起こしがありません",
            ),
        }
        return

    _history_cancel.clear()
    transcript = files["transcript"][0].read_text(encoding="utf-8")
    yield {
        **_history_busy(panel),
        history_status: notice("議事録を作成しています。", "info", "処理中"),
        history_progress: gr.update(visible=True, value=job("議事録を作成しています", 0)),
    }

    thread, state, box = _track(
        lambda progress: summarize_to_markdown(
            transcript,
            meeting_title=_title_from_stem(stem),
            source_label="保存済みの文字起こし",
            on_progress=_history_checked(progress),
        )
    )
    while thread.is_alive() and not _history_cancel.is_set():
        yield {
            history_progress: gr.update(visible=True, value=job("議事録を作成しています", state["pct"])),
        }
        thread.join(0.4)

    restored = _history_job_restored(stem, panel)
    if _history_cancel.is_set() or isinstance(box.get("error"), _Cancelled):
        yield {
            **restored,
            history_status: notice("議事録の作成をキャンセルしました。", "info", "キャンセルしました"),
        }
        return
    if "error" in box:
        yield {**restored, history_status: _summary_failed_notice(box["error"])}
        return

    markdown, provider = box["result"]
    md_path = SUMMARIES_DIR / f"{stem}.md"
    save_markdown(markdown, md_path)
    yield {**_history_job_restored(stem, panel), history_status: saved_notice(md_path, provider)}


def remake_transcript_and_minutes(
    stem: str | None,
    whisper_model: str,
    language: str,
    panel: str = "transcript",
):
    """Rebuild transcript from saved audio, then create minutes from it."""
    stem = _session_stem(stem)
    panel = panel or "transcript"
    if stem is None:
        yield {
            history_transcript_btn: gr.update(interactive=False),
            history_cancel_btn: gr.update(visible=False),
            history_progress: gr.update(visible=False),
            history_status: notice("作成する回が選ばれていません。", "warning"),
        }
        return
    files = _session_files(stem)
    if not files["audio"]:
        yield {
            **_history_job_restored(stem, panel),
            history_status: notice(
                "音声ファイルがありません。収録かアップロードから作成してください。",
                "warning",
                "音声がありません",
            ),
        }
        return

    _history_cancel.clear()
    audio_path = files["audio"][0]
    yield {
        **_history_busy(panel),
        history_status: notice("文字起こしをしています。", "info", "処理中"),
        history_progress: gr.update(visible=True, value=job("文字起こしをしています", None)),
    }

    thread, state, box = _track(
        lambda progress: transcribe(
            audio_path,
            model_size=_whisper_size(whisper_model),
            language=_language(language),
            on_progress=_history_checked(progress),
        )
    )
    while thread.is_alive() and not _history_cancel.is_set():
        yield {
            history_progress: gr.update(visible=True, value=job("文字起こしをしています", state["pct"])),
        }
        thread.join(0.4)

    restored = _history_job_restored(stem, panel)
    if _history_cancel.is_set() or isinstance(box.get("error"), _Cancelled):
        yield {
            **restored,
            history_status: notice("文字起こしをキャンセルしました。", "info", "キャンセルしました"),
        }
        return
    if "error" in box:
        yield {**restored, history_status: notice(str(box["error"]), "error", "文字起こしに失敗しました")}
        return
    result = box["result"]
    if not result.text:
        yield {
            **restored,
            history_status: notice("音声から発話を検出できませんでした。", "warning", "発話がありません"),
        }
        return

    txt_path = SUMMARIES_DIR / f"{stem}.txt"
    txt_path.write_text(result.text, encoding="utf-8")
    yield {
        history_tx: transcript_view(result.text),
        history_txt: _ready(txt_path),
        history_status: notice("議事録を作成しています。", "info", "処理中"),
        history_progress: gr.update(visible=True, value=job("議事録を作成しています", 0)),
    }

    thread, state, box = _track(
        lambda progress: summarize_to_markdown(
            result.text,
            meeting_title=_title_from_stem(stem),
            source_label="保存済みの音声",
            on_progress=_history_checked(progress),
        )
    )
    while thread.is_alive() and not _history_cancel.is_set():
        yield {
            history_progress: gr.update(visible=True, value=job("議事録を作成しています", state["pct"])),
        }
        thread.join(0.4)

    restored = _history_job_restored(stem, panel)
    if _history_cancel.is_set() or isinstance(box.get("error"), _Cancelled):
        yield {
            **restored,
            history_status: notice(
                "議事録の作成をキャンセルしました。文字起こしは残しています。",
                "info",
                "キャンセルしました",
            ),
        }
        return
    if "error" in box:
        yield {**restored, history_status: _summary_failed_notice(box["error"])}
        return

    markdown, provider = box["result"]
    md_path = SUMMARIES_DIR / f"{stem}.md"
    save_markdown(markdown, md_path)
    yield {**_history_job_restored(stem, panel), history_status: saved_notice(md_path, provider)}


def delete_saved(stem: str | None, kind: str, panel: str = "minutes"):
    stem = _session_stem(stem)
    names = {"all": "この回のファイル", "audio": "音声", "minutes": "議事録", "transcript": "文字起こし"}
    if stem is None:
        return (*refresh_history(panel=panel), notice("削除する議事録が選ばれていません。", "warning"))
    files = _session_files(stem)
    targets = [path for group in files.values() for path in group] if kind == "all" else files[kind]
    removed = 0
    for path in targets:
        path.unlink(missing_ok=True)
        removed += 1
    message = (
        notice(f"{names[kind]}を削除しました。", "success", "削除しました")
        if removed
        else notice(f"削除できる{names[kind]}はありません。", "warning")
    )
    return (*refresh_history(stem, panel), message)


# ---------------------------------------------------------------- layout

# Gradio 4 は theme/css を Blocks に、Gradio 6 は launch() に渡す
_THEME = build_theme()
with gr.Blocks(
    **_kwargs(
        gr.Blocks.__init__,
        title="micAI 議事録作成システム",
        fill_width=True,
        theme=_THEME,
        css=CSS,
    )
) as demo:
    header_html = _html(header())

    with gr.Tabs(elem_classes=["main-tabs"]):
        with gr.Tab("会議を収録"):
            with gr.Row(elem_classes=["workspace"]):
                with gr.Column(scale=0, min_width=380, elem_classes=["settings-col"]):
                    _step(1, "会議の情報")
                    title = gr.Textbox(
                        label="会議名",
                        info="ファイル名と議事録の見出しに使います。",
                        placeholder="例：定例ミーティング",
                        lines=1,
                    )
                    _step(2, "収録方法", "音声の取り込み元を選びます。")
                    mode = gr.Radio(
                        list(MODE_LABELS.keys()),
                        value="対面の会議",
                        label="会議の形式",
                    )
                    mic = gr.Dropdown(_mic_choices(), value=DEFAULT_MIC, label="マイク")
                    system = gr.Dropdown(
                        _system_choices(),
                        value=DEFAULT_SPEAKER,
                        label="会議音声の装置" if sys.platform == "darwin" else "会議音声の再生デバイス",
                        info=(
                            "BlackHole など、会議アプリの出力先にしている装置を選びます。"
                            if sys.platform == "darwin"
                            else "Meet や Zoom の音声が聞こえているスピーカー／ヘッドホンを選びます。"
                        ),
                        visible=False,
                    )
                    refresh_btn = gr.Button(
                        "デバイスを再読み込み", variant="secondary", size="sm",
                        elem_classes=["btn-text"],
                    )
                    _step(3, "文字起こしの設定")
                    with gr.Row(elem_classes=["pair"]):
                        whisper_model = gr.Dropdown(
                            WHISPER_MODELS, value=WHISPER_MODELS[0], label="精度（Whisper モデル）"
                        )
                        language = gr.Dropdown(LANGUAGES, value="ja", label="話されている言語")

                with gr.Column(scale=1, elem_classes=["main-col"]):
                    rec_panel = _html(panel("idle"))
                    start_btn = gr.Button(
                        "収録を開始", variant="primary", elem_classes=["btn-lg", "rec-start"]
                    )
                    with gr.Row(visible=False, elem_classes=["rec-actions"]) as rec_side:
                        with gr.Column(elem_classes=["rec-side"], scale=0, min_width=220):
                            pause_btn = gr.Button("一時停止", elem_classes=["btn-lg"])
                            cancel_rec_btn = gr.Button("収録をキャンセル", elem_classes=["btn-lg"])
                        with gr.Column(elem_classes=["rec-main"], scale=1, min_width=0):
                            stop_btn = gr.Button(
                                "停止して議事録を作成",
                                variant="stop",
                                elem_classes=["btn-lg", "rec-stop"],
                            )
                    cancel_job_btn = gr.Button("作成をキャンセル", visible=False)
                    status = _html(
                        notice("設定を確認して「収録を開始」を押してください。", "info", "準備ができています")
                    )
                    progress = _html(visible=False)
                    timer = gr.Timer(1.0)

                    with gr.Column(visible=False, elem_classes=["results"]) as results:
                        _heading("作成結果")
                        with gr.Row(elem_classes=["downloads"]):
                            wav_dl = _download("音声")
                            md_dl = _download("議事録")
                            txt_dl = _download("文字起こし")
                        with gr.Tabs(elem_classes=["sub-tabs"]):
                            with gr.Tab("議事録"):
                                minutes_md = _markdown(
                                    elem_classes=["minutes", "minutes-panel"], buttons=["copy"]
                                )
                            with gr.Tab("文字起こし"):
                                transcript_out = _markdown(
                                    elem_classes=["minutes", "minutes-panel", "transcript"],
                                    buttons=["copy"],
                                )

        with gr.Tab("音声ファイルから作成"):
            with gr.Row(elem_classes=["workspace"]):
                with gr.Column(scale=0, min_width=380, elem_classes=["settings-col"]):
                    _step(1, "音声ファイル", "WAV・MP3・M4A などの録音を選びます。")
                    audio_in = gr.Audio(sources=["upload"], type="filepath", label="音声ファイル")
                    up_title = gr.Textbox(
                        label="会議名",
                        info="空欄の場合はファイル名を使います。",
                        placeholder="例：定例ミーティング",
                        lines=1,
                    )
                    _step(2, "文字起こしの設定")
                    with gr.Row(elem_classes=["pair"]):
                        up_model = gr.Dropdown(
                            WHISPER_MODELS, value=WHISPER_MODELS[0], label="精度（Whisper モデル）"
                        )
                        up_lang = gr.Dropdown(LANGUAGES, value="ja", label="話されている言語")
                    run_btn = gr.Button("議事録を作成", variant="primary", elem_classes=["btn-lg"])
                    up_cancel_btn = gr.Button("作成をキャンセル", visible=False)

                with gr.Column(scale=1, elem_classes=["main-col"]):
                    up_status = _html(
                        notice("音声ファイルを選んで「議事録を作成」を押してください。", "info", "準備ができています")
                    )
                    up_progress = _html(visible=False)
                    with gr.Column(visible=False, elem_classes=["results"]) as up_results:
                        _heading("作成結果")
                        with gr.Row(elem_classes=["downloads"]):
                            up_wav_dl = _download("音声")
                            up_md_dl = _download("議事録")
                            up_txt_dl = _download("文字起こし")
                        with gr.Tabs(elem_classes=["sub-tabs"]):
                            with gr.Tab("議事録"):
                                up_minutes = _markdown(
                                    elem_classes=["minutes", "minutes-panel"], buttons=["copy"]
                                )
                            with gr.Tab("文字起こし"):
                                up_transcript = _markdown(
                                    elem_classes=["minutes", "minutes-panel", "transcript"],
                                    buttons=["copy"],
                                )

        with gr.Tab("保存済みの議事録") as history_tab:
            history_panel = gr.State("minutes")
            with gr.Row(elem_classes=["workspace"]):
                with gr.Column(scale=0, min_width=380, elem_classes=["settings-col"]):
                    _heading(
                        "議事録を選ぶ",
                        "新しい順に表示しています。開いているタブに合わせて、議事録だけ、または文字起こしと議事録を作り直せます。",
                    )
                    history = gr.Dropdown([], label="議事録", interactive=True)
                    history_refresh = gr.Button(
                        "一覧を更新", variant="secondary", size="sm", elem_classes=["btn-text"]
                    )
                    with gr.Column(visible=False) as history_transcribe_settings:
                        _html('<p class="group-label">文字起こしの設定</p>')
                        with gr.Row(elem_classes=["pair"]):
                            history_model = gr.Dropdown(
                                WHISPER_MODELS, value=WHISPER_MODELS[0], label="精度（Whisper モデル）"
                            )
                            history_lang = gr.Dropdown(LANGUAGES, value="ja", label="話されている言語")
                    history_minutes_btn = gr.Button(
                        "議事録を作成",
                        variant="primary",
                        interactive=False,
                        visible=True,
                        elem_classes=["btn-lg"],
                    )
                    history_transcript_btn = gr.Button(
                        "文字起こしと議事録を作成",
                        variant="primary",
                        interactive=False,
                        visible=False,
                        elem_classes=["btn-lg"],
                    )
                    history_cancel_btn = gr.Button("作成をキャンセル", visible=False)
                    history_progress = _html(visible=False)
                    _html('<p class="group-label">ダウンロード</p>')
                    with gr.Column(elem_classes=["group-box"]):
                        with gr.Row(elem_classes=["downloads"]):
                            history_wav = _download("音声")
                            history_file = _download("議事録")
                            history_txt = _download("文字起こし")
                    _html('<p class="group-label">削除</p>')
                    with gr.Column(elem_classes=["group-box", "delete-box"]):
                        with gr.Row(elem_classes=["deletes"]):
                            del_wav = gr.Button("音声", variant="secondary", size="sm", interactive=False)
                            del_md = gr.Button("議事録", variant="secondary", size="sm", interactive=False)
                            del_txt = gr.Button("文字起こし", variant="secondary", size="sm", interactive=False)
                        del_all = gr.Button("この回をすべて削除", variant="stop", interactive=False)
                    history_status = _html()
                with gr.Column(scale=1, elem_classes=["main-col"]):
                    with gr.Tabs(elem_classes=["sub-tabs"]):
                        with gr.Tab("議事録") as history_md_tab:
                            history_md = _markdown(
                                elem_classes=["minutes", "minutes-panel"], buttons=["copy"]
                            )
                        with gr.Tab("文字起こし") as history_tx_tab:
                            history_tx = _markdown(
                                elem_classes=["minutes", "minutes-panel", "transcript"],
                                buttons=["copy"],
                            )

    settings = [title, mode, mic, system, refresh_btn, whisper_model, language]

    demo.load(header, outputs=header_html)
    demo.load(
        on_load,
        outputs=[start_btn, rec_side, pause_btn, stop_btn, cancel_rec_btn, rec_panel, status, results, progress, *settings],
        show_progress="hidden",
    )
    mode.change(on_mode_change, inputs=mode, outputs=[mic, system])
    refresh_btn.click(refresh_devices, outputs=[mic, system, status])
    start_btn.click(
        on_start,
        inputs=[mode, mic, system],
        outputs=[start_btn, rec_side, pause_btn, stop_btn, cancel_rec_btn, rec_panel, status, results, progress, *settings],
        show_progress="hidden",
        concurrency_id="record",
        concurrency_limit=1,
    )
    timer.tick(
        on_tick,
        outputs=[rec_panel, status],
        show_progress="hidden",
        concurrency_id="tick",
        concurrency_limit=1,
    )
    stop_btn.click(
        on_stop,
        inputs=[title, mode, whisper_model, language],
        outputs=[
            start_btn, rec_side, pause_btn, stop_btn, cancel_rec_btn, cancel_job_btn,
            rec_panel, status, progress, results,
            minutes_md, transcript_out, wav_dl, md_dl, txt_dl, *settings,
        ],
        show_progress="hidden",
        concurrency_id="minutes",
        concurrency_limit=1,
    )
    pause_btn.click(
        on_pause,
        outputs=[start_btn, rec_side, pause_btn, stop_btn, cancel_rec_btn, rec_panel, status, results, progress, *settings],
        show_progress="hidden",
        concurrency_id="control",
        concurrency_limit=1,
    )
    cancel_rec_btn.click(
        on_cancel_recording,
        outputs=[start_btn, rec_side, pause_btn, stop_btn, cancel_rec_btn, rec_panel, status, *settings],
        show_progress="hidden",
        concurrency_id="control",
        concurrency_limit=1,
    )
    cancel_job_btn.click(
        lambda: on_cancel_job("record"),
        outputs=status,
        show_progress="hidden",
        concurrency_id="control",
        concurrency_limit=1,
    )
    up_cancel_btn.click(
        lambda: on_cancel_job("upload"),
        outputs=up_status,
        show_progress="hidden",
        concurrency_id="control",
        concurrency_limit=1,
    )
    run_btn.click(
        process_upload,
        inputs=[audio_in, up_title, up_model, up_lang],
        outputs=[
            run_btn, up_cancel_btn, up_status, up_progress, up_results,
            up_minutes, up_transcript, up_wav_dl, up_md_dl, up_txt_dl,
        ],
        show_progress="hidden",
    )
    history_outputs = [
        history, history_md, history_tx, history_wav, history_file, history_txt,
        history_minutes_btn, history_transcript_btn, del_wav, del_md, del_txt, del_all,
        history_transcribe_settings, history_panel,
    ]
    history_job_outputs = [
        history_minutes_btn, history_transcript_btn, history_cancel_btn, history_progress,
        history, history_refresh, history_transcribe_settings, history_model, history_lang,
        history_md, history_tx, history_wav, history_file, history_txt,
        del_wav, del_md, del_txt, del_all, history_panel, history_status,
    ]
    history_tab.select(lambda: refresh_history(), outputs=history_outputs)
    history_refresh.click(
        lambda panel: refresh_history(panel=panel),
        inputs=history_panel,
        outputs=history_outputs,
    )
    history.change(open_history, inputs=[history, history_panel], outputs=history_outputs[1:])
    history_md_tab.select(
        lambda stem: select_history_panel("minutes", stem),
        inputs=history,
        outputs=[history_minutes_btn, history_transcript_btn, history_transcribe_settings, history_panel],
    )
    history_tx_tab.select(
        lambda stem: select_history_panel("transcript", stem),
        inputs=history,
        outputs=[history_minutes_btn, history_transcript_btn, history_transcribe_settings, history_panel],
    )
    history_minutes_btn.click(
        remake_minutes,
        inputs=[history, history_panel],
        outputs=history_job_outputs,
        show_progress="hidden",
        concurrency_id="minutes",
        concurrency_limit=1,
    )
    history_transcript_btn.click(
        remake_transcript_and_minutes,
        inputs=[history, history_model, history_lang, history_panel],
        outputs=history_job_outputs,
        show_progress="hidden",
        concurrency_id="minutes",
        concurrency_limit=1,
    )
    history_cancel_btn.click(
        lambda: on_cancel_job("history"),
        outputs=history_status,
        show_progress="hidden",
        concurrency_id="control",
        concurrency_limit=1,
    )
    for button, kind in (
        (del_all, "all"),
        (del_wav, "audio"),
        (del_md, "minutes"),
        (del_txt, "transcript"),
    ):
        button.click(
            lambda stem, panel, kind=kind: delete_saved(stem, kind, panel),
            inputs=[history, history_panel],
            outputs=[*history_outputs, history_status],
        )


if __name__ == "__main__":
    demo.queue(default_concurrency_limit=8).launch(
        **_kwargs(
            demo.launch,
            server_name="127.0.0.1",
            server_port=7860,
            inbrowser=False,
            theme=_THEME,
            css=CSS,
        )
    )
