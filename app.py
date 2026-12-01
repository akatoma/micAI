"""micAI - local meeting recorder → transcript → Markdown minutes."""

from __future__ import annotations

import html
import math
import re
import shutil
import sys
import threading
from datetime import datetime
from pathlib import Path

import gradio as gr

from src.devices import (
    list_input_devices,
    list_loopback_devices,
    loopback_available,
    loopback_install_message,
    refresh_portaudio,
)
from src.recorder import recording_status, start_recording, stop_recording
from src.summarizer import save_markdown, summarize_to_markdown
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
    return gr.HTML(
        value,
        elem_classes=["plain"],
        apply_default_css=False,
        padding=False,
        container=False,
        **kwargs,
    )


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
    files = sorted(SUMMARIES_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    choices = []
    for p in files:
        stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y/%m/%d %H:%M")
        name = re.sub(r"^\d{8}_\d{6}_", "", p.stem)
        choices.append((f"{stamp}　{name}", str(p)))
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


def on_start(mode_label: str, mic_label: str, system_label: str):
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
    locked = gr.update(interactive=False)
    return {
        start_btn: gr.update(visible=False),
        stop_btn: gr.update(visible=True),
        rec_panel: panel("recording"),
        status: notice(
            "会議が終わったら「停止して議事録を作成」を押してください。", "info", "収録しています"
        ),
        results: gr.update(visible=False),
        progress: gr.update(visible=False),
        **{c: locked for c in settings},
    }


def on_tick():
    st = recording_status()
    if not st["recording"]:
        return {rec_panel: gr.skip(), status: gr.skip()}
    out = {rec_panel: panel("recording", st["elapsed"], st["levels"])}
    if st["elapsed"] >= 5:
        silent = [TRACK_JA[k] for k, v in st["peaks"].items() if v < SILENT_PEAK]
        if "マイク" in silent:
            out[status] = notice(_mic_silent_message(), "warning", "マイクが無音です")
        elif silent:
            out[status] = notice(_system_silent_message(), "warning", "システム音声が無音です")
    return out


def on_stop(title: str, mode_label: str, whisper_model: str, language: str):
    unlocked = gr.update(interactive=True)
    idle = {
        start_btn: gr.update(visible=True),
        stop_btn: gr.update(visible=False),
        **{c: unlocked for c in settings},
    }
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = _safe_title(title)
    wav_path = RECORDINGS_DIR / f"{stamp}_{safe}.wav"
    try:
        path, elapsed, peaks = stop_recording(wav_path)
    except Exception as exc:  # noqa: BLE001
        yield {
            **idle,
            rec_panel: panel("idle"),
            status: notice(str(exc), "error", "録音を保存できませんでした"),
        }
        return

    yield {
        **idle,
        start_btn: gr.update(visible=True, interactive=False),
        rec_panel: panel("processing", elapsed),
        status: notice(
            "文字起こしをしています。初回はモデルのダウンロードに数分かかることがあります。",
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

    done = {
        start_btn: gr.update(visible=True, interactive=True),
        rec_panel: panel("done", elapsed),
        progress: gr.update(visible=False),
    }
    if all(v < SILENT_PEAK for v in peaks.values()):
        yield {
            **done,
            status: notice(
                "録音は保存しましたが、音声がほぼ無音でした。デバイスの選択とマイクの許可を確認してください。",
                "warning",
                "音声が記録されていません",
            ),
        }
        return

    thread, state, box = _track(
        lambda report: transcribe(
            path, model_size=_whisper_size(whisper_model), language=_language(language), on_progress=report
        )
    )
    while thread.is_alive():
        yield {progress: gr.update(visible=True, value=job("文字起こしをしています", state["pct"]))}
        thread.join(0.4)
    if "error" in box:
        yield {**done, status: notice(str(box["error"]), "error", "文字起こしに失敗しました")}
        return
    result = box["result"]

    if not result.text:
        yield {
            **done,
            status: notice("音声から発話を検出できませんでした。", "warning", "発話がありません"),
        }
        return

    txt_path = SUMMARIES_DIR / f"{stamp}_{safe}.txt"
    txt_path.write_text(result.text, encoding="utf-8")
    yield {
        transcript_out: transcript_view(result.text),
        txt_dl: _ready(txt_path),
        status: notice("議事録を作成しています。", "info", "処理中"),
        progress: gr.update(visible=True, value=job("議事録を作成しています", 0)),
    }

    thread, state, box = _track(
        lambda report: summarize_to_markdown(
            result.text,
            meeting_title=title or None,
            source_label=SOURCE_JA[MODE_LABELS[mode_label]],
            duration_sec=elapsed,
            on_progress=report,
        )
    )
    while thread.is_alive():
        yield {progress: gr.update(visible=True, value=job("議事録を作成しています", state["pct"]))}
        thread.join(0.4)
    if "error" in box:
        yield {**done, status: notice(str(box["error"]), "error", "要約に失敗しました")}
        return
    markdown, provider = box["result"]

    md_path = SUMMARIES_DIR / f"{stamp}_{safe}.md"
    save_markdown(markdown, md_path)
    yield {
        **done,
        status: saved_notice(md_path, provider),
        minutes_md: markdown,
        md_dl: _ready(md_path),
    }


# ---------------------------------------------------------------- upload tab


def process_upload(audio_file, title: str, whisper_model: str, language: str):
    if audio_file is None:
        yield {up_status: notice("音声ファイルを選択してください。", "error", "ファイルがありません")}
        return

    path = Path(audio_file)
    busy = gr.update(interactive=False)
    yield {
        run_btn: busy,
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
    finished = {run_btn: ready, up_progress: gr.update(visible=False)}

    thread, state, box = _track(
        lambda report: transcribe(
            path, model_size=_whisper_size(whisper_model), language=_language(language), on_progress=report
        )
    )
    while thread.is_alive():
        yield {up_progress: gr.update(visible=True, value=job("文字起こしをしています", state["pct"]))}
        thread.join(0.4)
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

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe = _safe_title(title, path.stem)
    saved_audio = RECORDINGS_DIR / f"{stamp}_{safe}{path.suffix.lower() or '.wav'}"
    if saved_audio.resolve() != path.resolve():
        shutil.copyfile(path, saved_audio)
    txt_path = SUMMARIES_DIR / f"{stamp}_{safe}.txt"
    txt_path.write_text(result.text, encoding="utf-8")
    yield {
        up_transcript: transcript_view(result.text),
        up_wav_dl: _ready(saved_audio),
        up_txt_dl: _ready(txt_path),
        up_status: notice("議事録を作成しています。", "info", "処理中"),
        up_progress: gr.update(visible=True, value=job("議事録を作成しています", 0)),
    }
    thread, state, box = _track(
        lambda report: summarize_to_markdown(
            result.text,
            meeting_title=title or path.stem,
            source_label="アップロード音声",
            on_progress=report,
        )
    )
    while thread.is_alive():
        yield {up_progress: gr.update(visible=True, value=job("議事録を作成しています", state["pct"]))}
        thread.join(0.4)
    if "error" in box:
        yield {**finished, up_status: notice(str(box["error"]), "error", "要約に失敗しました")}
        return
    markdown, provider = box["result"]

    md_path = SUMMARIES_DIR / f"{stamp}_{safe}.md"
    save_markdown(markdown, md_path)
    yield {
        **finished,
        up_status: saved_notice(md_path, provider),
        up_minutes: markdown,
        up_md_dl: _ready(md_path),
    }


# ---------------------------------------------------------------- history tab


def refresh_history():
    choices = _history_choices()
    value = choices[0][1] if choices else None
    return (gr.update(choices=choices, value=value), *open_history(value))


def _sidecars(md_path: Path) -> tuple[Path | None, Path | None, str]:
    """Audio and transcript saved with the same timestamp and title as the minutes."""
    txt = md_path.with_suffix(".txt")
    audio = next(iter(sorted(RECORDINGS_DIR.glob(md_path.stem + ".*"))), None)
    text = (
        txt.read_text(encoding="utf-8")
        if txt.exists()
        else "この議事録には、一緒に保存された文字起こしがありません。"
    )
    return audio, txt if txt.exists() else None, transcript_view(text)


def open_history(path: str | None):
    empty = ("保存済みの議事録はまだありません。", "", _ready(None), _ready(None), _ready(None))
    if not path or not Path(path).exists():
        return empty
    md_path = Path(path)
    audio, txt, text = _sidecars(md_path)
    return md_path.read_text(encoding="utf-8"), text, _ready(audio), _ready(md_path), _ready(txt)


# ---------------------------------------------------------------- layout

with gr.Blocks(title="micAI 議事録作成システム", fill_width=True) as demo:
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
                    with gr.Row(elem_classes=["action-row"]):
                        start_btn = gr.Button("収録を開始", variant="primary", elem_classes=["btn-lg"])
                        stop_btn = gr.Button(
                            "停止して議事録を作成", variant="stop", visible=False,
                            elem_classes=["btn-lg"],
                        )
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
                                minutes_md = gr.Markdown(
                                    elem_classes=["minutes", "minutes-panel"], buttons=["copy"]
                                )
                            with gr.Tab("文字起こし"):
                                transcript_out = gr.Markdown(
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
                                up_minutes = gr.Markdown(
                                    elem_classes=["minutes", "minutes-panel"], buttons=["copy"]
                                )
                            with gr.Tab("文字起こし"):
                                up_transcript = gr.Markdown(
                                    elem_classes=["minutes", "minutes-panel", "transcript"],
                                    buttons=["copy"],
                                )

        with gr.Tab("保存済みの議事録") as history_tab:
            with gr.Row(elem_classes=["workspace"]):
                with gr.Column(scale=0, min_width=380, elem_classes=["settings-col"]):
                    _heading("議事録を選ぶ", "新しい順に表示しています。")
                    history = gr.Dropdown([], label="議事録", interactive=True)
                    history_refresh = gr.Button(
                        "一覧を更新", variant="secondary", size="sm", elem_classes=["btn-text"]
                    )
                    with gr.Row(elem_classes=["downloads"]):
                        history_wav = _download("音声")
                        history_file = _download("議事録")
                        history_txt = _download("文字起こし")
                with gr.Column(scale=1, elem_classes=["main-col"]):
                    with gr.Tabs(elem_classes=["sub-tabs"]):
                        with gr.Tab("議事録"):
                            history_md = gr.Markdown(
                                elem_classes=["minutes", "minutes-panel"], buttons=["copy"]
                            )
                        with gr.Tab("文字起こし"):
                            history_tx = gr.Markdown(
                                elem_classes=["minutes", "minutes-panel", "transcript"],
                                buttons=["copy"],
                            )

    settings = [title, mode, mic, system, refresh_btn, whisper_model, language]

    demo.load(header, outputs=header_html)
    mode.change(on_mode_change, inputs=mode, outputs=[mic, system])
    refresh_btn.click(refresh_devices, outputs=[mic, system, status])
    start_btn.click(
        on_start,
        inputs=[mode, mic, system],
        outputs=[start_btn, stop_btn, rec_panel, status, results, progress, *settings],
        show_progress="hidden",
    )
    timer.tick(on_tick, outputs=[rec_panel, status], show_progress="hidden")
    stop_btn.click(
        on_stop,
        inputs=[title, mode, whisper_model, language],
        outputs=[
            start_btn, stop_btn, rec_panel, status, progress, results,
            minutes_md, transcript_out, wav_dl, md_dl, txt_dl, *settings,
        ],
        show_progress="hidden",
    )
    run_btn.click(
        process_upload,
        inputs=[audio_in, up_title, up_model, up_lang],
        outputs=[
            run_btn, up_status, up_progress, up_results,
            up_minutes, up_transcript, up_wav_dl, up_md_dl, up_txt_dl,
        ],
        show_progress="hidden",
    )
    history_tab.select(
        refresh_history,
        outputs=[history, history_md, history_tx, history_wav, history_file, history_txt],
    )
    history_refresh.click(
        refresh_history,
        outputs=[history, history_md, history_tx, history_wav, history_file, history_txt],
    )
    history.change(
        open_history,
        inputs=history,
        outputs=[history_md, history_tx, history_wav, history_file, history_txt],
    )


if __name__ == "__main__":
    demo.queue().launch(
        server_name="127.0.0.1",
        server_port=7860,
        inbrowser=False,
        theme=build_theme(),
        css=CSS,
    )
