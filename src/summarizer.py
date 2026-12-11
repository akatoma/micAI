"""Summarize meeting transcripts into Markdown notes."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import json
import urllib.error
import urllib.request

from dotenv import load_dotenv

load_dotenv()

SUMMARY_SYSTEM_PROMPT = """\
あなたは会議ノート作成の専門家です。
与えられた文字起こしから、読みやすい日本語の Markdown 議事録を作成してください。

必ず次の見出しを使い、各見出しのあとに空行を入れてから本文を書いてください。
該当がなければ本文は「なし」とのみ書いてください。

# 会議サマリー

## 概要

（2〜4文の段落）

## 議題

- 項目1
- 項目2

## 決定事項

- 項目1

## アクションアイテム

- [ ] 担当者: 内容（期限）

## 論点・議論のポイント

- 項目1

## 次回までの宿題 / 未決事項

- 項目1

## 詳細メモ

（短い段落。必要なら箇条書き）

出力例（この形を厳守）:

# 会議サマリー

## 概要

本日は新機能の進捗確認を行った。来週のリリース可否が主な論点だった。

## 議題

- 開発進捗の共有
- リリース判断

## 決定事項

- リリース日を来週木曜に決定

## アクションアイテム

- [ ] 田中: 手順書を作成（水曜まで）

## 論点・議論のポイント

- 負荷試験の結果が未確定

## 次回までの宿題 / 未決事項

- 負荷試験の最終結果待ち

## 詳細メモ

開発は予定どおり。試験完了後に案内文を送る。

ルール:
- 見出しと本文のあいだ、箇条書きの各項目は必ず改行する
- 複数の `-` や `- [ ]` を1行に繋げない
- 事実に基づき、推測は推測と明記する
- 冗長な相槌は省略し、要点を簡潔に
- 発言の時刻、時間帯、タイムスタンプは書かない
- 同じ文・同じ段落を繰り返さない
- 文字起こしに無い話題を作らない
- 出力は Markdown 本文のみ（コードフェンスで囲まない）
- 全体でおおむね 800〜1500 字に収める
"""

PARTIAL_SYSTEM_PROMPT = """\
あなたは会議ノート作成の専門家です。
与えられた文字起こしの一部分から、後で全体議事録にまとめるための要点だけを抽出してください。

ルール:
- 1行に1項目の箇条書き（`- 内容`）
- 事実だけ。推測しない
- 同じ内容を繰り返さない
- 文字起こしに無い話題を作らない
- 200〜400 字程度
"""

# Keep prompts inside a modest context so small local models stay stable.
_CHUNK_CHARS = 3500
_FINAL_PARTIAL_CHARS = 6000


def _ollama_root() -> str:
    return os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/").removesuffix("/v1")


def _ollama_models() -> list[str] | None:
    """Installed model names, or None when Ollama is not running."""
    try:
        with urllib.request.urlopen(f"{_ollama_root()}/api/tags", timeout=1.5) as resp:
            if resp.status != 200:
                return None
            data = json.load(resp)
    except Exception:
        return None
    return [m["name"] for m in data.get("models", [])]


def _pick_ollama_model(wanted: str, installed: list[str]) -> str | None:
    for name in installed:
        if name == wanted or name == f"{wanted}:latest" or name.split(":")[0] == wanted:
            return name
    return installed[0] if installed else None


def resolve_model() -> str:
    """Model Ollama will use. Raises when Ollama is down or has no models."""
    model = _pick_ollama_model(os.getenv("OLLAMA_MODEL", "llama3.2"), _ollama_models() or [])
    if not model:
        raise RuntimeError(
            "Ollama が起動していないか、モデルがインストールされていません。"
            "Ollama を起動し、`ollama pull` でモデルを入れてください。"
        )
    return model


def summarize_to_markdown(
    transcript: str,
    *,
    meeting_title: str | None = None,
    source_label: str | None = None,
    duration_sec: float | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> tuple[str, str]:
    if not transcript.strip():
        raise ValueError("文字起こしが空のため要約できません")

    model = resolve_model()
    title = meeting_title or f"会議メモ {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    meta_lines = [f"タイトル: {title}"]
    if source_label:
        meta_lines.append(f"収録元: {source_label}")
    if duration_sec is not None:
        meta_lines.append(f"収録時間: {int(duration_sec)} 秒")
    meta_lines.append(f"作成日時: {datetime.now().isoformat(timespec='seconds')}")
    meta = "\n".join(meta_lines)

    if on_progress:
        on_progress(0)

    try:
        chunks = _split_transcript(transcript, _CHUNK_CHARS)
        if len(chunks) == 1:
            content = _one_shot_summary(model, meta, chunks[0], on_progress)
        else:
            content = _map_reduce_summary(model, meta, chunks, on_progress)
    except Exception as exc:  # noqa: BLE001
        reason = str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__
        raise RuntimeError(f"Ollama・{model} の呼び出しに失敗しました: {reason}") from exc

    if on_progress:
        on_progress(100)

    markdown = _clean_markdown(content)
    if _looks_like_repetition_failure(markdown):
        raise RuntimeError(
            "要約結果が同じ文の繰り返しになりました。"
            "メモリを空けてから「保存済みの議事録」で作り直すか、"
            "より安定しやすいモデル（例: qwen3.5:4b）を .env の OLLAMA_MODEL に設定してください。"
        )
    return _without_time_ranges(markdown), "ollama"


def _one_shot_summary(
    model: str,
    meta: str,
    transcript: str,
    on_progress: Callable[[int], None] | None,
) -> str:
    user_prompt = (
        "次の会議メタ情報と文字起こしから Markdown 議事録を作成してください。\n\n"
        "## メタ情報\n"
        + meta
        + "\n\n## 文字起こし\n"
        + transcript
    )
    return _stream_chat(
        model,
        [
            {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        on_progress,
        progress_start=0,
        progress_end=95,
        num_predict=1800,
    )


def _map_reduce_summary(
    model: str,
    meta: str,
    chunks: list[str],
    on_progress: Callable[[int], None] | None,
) -> str:
    partials: list[str] = []
    for index, chunk in enumerate(chunks):
        start = int(90 * index / len(chunks))
        end = int(90 * (index + 1) / len(chunks))
        user_prompt = (
            f"これは全体の {index + 1}/{len(chunks)} 部分です。"
            "この部分の要点だけを箇条書きで抽出してください。\n\n"
            f"## メタ情報\n{meta}\n\n## 文字起こし（部分）\n{chunk}"
        )
        partial = _stream_chat(
            model,
            [
                {"role": "system", "content": PARTIAL_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            on_progress,
            progress_start=start,
            progress_end=end,
            num_predict=700,
        )
        partial = _collapse_repeats(partial).strip()
        if partial:
            partials.append(f"### 部分 {index + 1}\n{partial}")

    joined = "\n\n".join(partials)
    if len(joined) > _FINAL_PARTIAL_CHARS:
        joined = joined[:_FINAL_PARTIAL_CHARS] + "\n…"

    final_prompt = (
        "次の会議メタ情報と、文字起こしから抽出した部分要点を統合し、"
        "指定の見出し構成の Markdown 議事録を1つ作成してください。"
        "部分要点に無い内容は書かないでください。\n\n"
        f"## メタ情報\n{meta}\n\n## 部分要点\n{joined}"
    )
    return _stream_chat(
        model,
        [
            {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": final_prompt},
        ],
        on_progress,
        progress_start=90,
        progress_end=98,
        num_predict=1800,
    )


def _stream_chat(
    model: str,
    messages: list[dict],
    on_progress: Callable[[int], None] | None,
    *,
    progress_start: int = 0,
    progress_end: int = 95,
    num_predict: int = 1800,
) -> str:
    """Read Ollama's native chat stream. Thinking is off so answers are not delayed."""
    payload = json.dumps(
        {
            "model": model,
            "messages": messages,
            "stream": True,
            "think": False,
            "options": {
                "temperature": 0.2,
                "repeat_penalty": 1.25,
                "num_ctx": int(os.getenv("OLLAMA_NUM_CTX", "8192")),
                "num_predict": num_predict,
            },
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{_ollama_root()}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    timeout = float(os.getenv("SUMMARY_TIMEOUT_SEC", "600"))
    parts: list[str] = []
    chars = 0
    span = max(1, progress_end - progress_start)
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(_ollama_http_error(exc)) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Ollama に接続できません（{exc.reason}）") from exc
    with response:
        for raw in response:
            if not raw.strip():
                continue
            event = json.loads(raw.decode("utf-8"))
            if event.get("error"):
                raise RuntimeError(str(event["error"]))
            delta = (event.get("message") or {}).get("content") or ""
            if delta:
                parts.append(delta)
                chars += len(delta)
                # Stop early if the model starts looping the same sentence.
                if chars > 400 and _recent_text_is_looping("".join(parts)):
                    break
                if on_progress:
                    local = min(0.95, 1 - math.exp(-chars / 700))
                    on_progress(progress_start + int(span * local))
            if event.get("done"):
                break
    return "".join(parts)


def _ollama_http_error(exc: urllib.error.HTTPError) -> str:
    """Turn Ollama's HTTP body into a short, actionable message."""
    body = ""
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = str(json.loads(raw).get("error") or raw)
        except json.JSONDecodeError:
            body = raw
    except Exception:  # noqa: BLE001
        body = ""
    detail = " ".join(body.split())
    lower = detail.lower()
    if "allocate" in lower or "out of memory" in lower or "oom" in lower:
        return (
            "メモリ不足でモデルを読み込めませんでした。"
            "他のアプリを閉じて空きメモリを確保してから、もう一度お試しください。"
        )
    if detail:
        return f"Ollama エラー（HTTP {exc.code}）: {detail[:200]}"
    return f"Ollama エラー（HTTP {exc.code} {exc.reason}）"


def save_markdown(markdown: str, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(format_minutes_markdown(markdown), encoding="utf-8")
    return path


def format_minutes_markdown(content: str) -> str:
    """Normalize model output into readable Markdown with clear headings and lists."""
    return _clean_markdown(content)


_TIME_RANGE = re.compile(
    r"\[?\d{1,2}:\d{2}(?::\d{2})?\s*[～〜–—-]\s*\d{1,2}:\d{2}(?::\d{2})?\]?\s*"
)


def _without_time_ranges(markdown: str) -> str:
    return _TIME_RANGE.sub("", markdown)


def _strip_fence(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


_KNOWN_HEADINGS = (
    "# 会議サマリー",
    "## 概要",
    "## 議題",
    "## 決定事項",
    "## アクションアイテム",
    "## 論点・議論のポイント",
    "## 次回までの宿題 / 未決事項",
    "## 詳細メモ",
)


def _clean_markdown(content: str) -> str:
    markdown = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
    if markdown.startswith("```"):
        markdown = _strip_fence(markdown)
    markdown = _normalize_heading_layout(markdown)
    markdown = _break_glued_list_items(markdown)
    markdown = _collapse_repeats(markdown)
    markdown = _normalize_heading_layout(markdown)
    markdown = _break_glued_list_items(markdown)
    return _finalize_minutes_layout(markdown)


def _normalize_heading_layout(markdown: str) -> str:
    """Force each known heading onto its own line with a blank line after it."""
    # Longest first so "# 会議サマリー" wins over shorter prefixes.
    for heading in sorted(_KNOWN_HEADINGS, key=len, reverse=True):
        markdown = re.sub(rf"({re.escape(heading)})(?!\n)", r"\1\n\n", markdown)
    # If a heading shares a line with trailing body text already separated by spaces.
    for heading in _KNOWN_HEADINGS:
        markdown = re.sub(
            rf"(?m)^({re.escape(heading)})[ \t]+(.+)$",
            r"\1\n\n\2",
            markdown,
        )
    return markdown


def _break_glued_list_items(markdown: str) -> str:
    """Split '- a- b' / '- [ ] a- b' / '* a* b' into one item per line."""
    markdown = re.sub(r"(?<!\n)(?<!^)(?=-\s\[\s?[xX ]?\]\s)", "\n", markdown)
    markdown = re.sub(r"(?<!\n)(?<!^)(?=-\s)", "\n", markdown)
    markdown = re.sub(r"(?<!\n)(?<!^)(?=\*\s)", "\n", markdown)
    return markdown


def _finalize_minutes_layout(markdown: str) -> str:
    lines = [line.rstrip() for line in markdown.splitlines()]
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            continue
        if stripped in _KNOWN_HEADINGS:
            if out and out[-1] != "":
                out.append("")
            out.append(stripped)
            out.append("")
            continue
        if stripped.startswith(("- ", "* ", "- [")):
            if out and out[-1] and not out[-1].startswith(("- ", "* ", "- [")) and out[-1] != "":
                out.append("")
            if stripped.startswith("* "):
                stripped = "- " + stripped[2:]
            out.append(stripped)
            continue
        out.append(stripped)
    # Drop trailing blank lines and collapse 3+ blanks to 1.
    text = "\n".join(out).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def _split_transcript(text: str, max_chars: int) -> list[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) == 1:
        paragraphs = [line.strip() for line in text.splitlines() if line.strip()]
    pieces: list[str] = []
    for part in paragraphs:
        if len(part) <= max_chars:
            pieces.append(part)
            continue
        for start in range(0, len(part), max_chars):
            pieces.append(part[start : start + max_chars])
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for part in pieces:
        extra = len(part) + (2 if current else 0)
        if current and size + extra > max_chars:
            chunks.append("\n\n".join(current))
            current = [part]
            size = len(part)
        else:
            current.append(part)
            size += extra
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def _collapse_repeats(text: str) -> str:
    """Drop consecutive duplicate paragraphs and runaway identical sentences."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    kept: list[str] = []
    for paragraph in paragraphs:
        lines = [line.rstrip() for line in paragraph.splitlines()]
        if any(line.lstrip().startswith(("- ", "* ", "- [")) for line in lines):
            compact_lines: list[str] = []
            for line in lines:
                item = line.strip()
                if not item:
                    continue
                if compact_lines and compact_lines[-1] == item:
                    continue
                compact_lines.append(item)
            cleaned = "\n".join(compact_lines)
        else:
            sentences = [s.strip() for s in re.split(r"(?<=[。．？！?])", paragraph) if s.strip()]
            compact: list[str] = []
            for sentence in sentences:
                if compact and compact[-1] == sentence:
                    continue
                if len(compact) >= 2 and sentence == compact[-2]:
                    continue
                compact.append(sentence)
            cleaned = "".join(compact).strip() if compact else paragraph
        if kept and kept[-1] == cleaned:
            continue
        kept.append(cleaned)
    return "\n\n".join(kept)


def _recent_text_is_looping(text: str) -> bool:
    tail = text[-800:]
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    if len(lines) < 4:
        return False
    last = lines[-1]
    if len(last) < 20:
        return False
    return sum(1 for line in lines[-8:] if line == last) >= 4


def _looks_like_repetition_failure(markdown: str) -> bool:
    lines = [line.strip() for line in markdown.splitlines() if line.strip() and not line.startswith("#")]
    if len(lines) < 6:
        return False
    counts: dict[str, int] = {}
    for line in lines:
        counts[line] = counts.get(line, 0) + 1
    most = max(counts.values())
    return most >= 5 and most / len(lines) >= 0.4
