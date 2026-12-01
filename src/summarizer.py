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

必ず次の見出し構成を使ってください（該当がなければ「なし」と書く）:

# 会議サマリー
## 概要
## 議題
## 決定事項
## アクションアイテム
## 論点・議論のポイント
## 次回までの宿題 / 未決事項
## 詳細メモ

ルール:
- 事実に基づき、推測は推測と明記する
- アクションアイテムは `- [ ] 担当者: 内容（期限）` 形式
- 冗長な相槌は省略し、要点を簡潔に
- 発言の時刻、時間帯、タイムスタンプは書かない
- 出力は Markdown 本文のみ（コードフェンスで囲まない）
"""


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

    user_prompt = (
        "次の会議メタ情報と文字起こしから Markdown 議事録を作成してください。\n\n"
        "## メタ情報\n"
        + "\n".join(meta_lines)
        + "\n\n## 文字起こし\n"
        + transcript
    )

    if on_progress:
        on_progress(0)
    try:
        content = _stream_chat(
            model,
            [
                {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            on_progress,
        )
    except Exception as exc:  # noqa: BLE001
        reason = str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__
        raise RuntimeError(f"Ollama・{model} の呼び出しに失敗しました: {reason}") from exc
    if on_progress:
        on_progress(100)
    markdown = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
    if markdown.startswith("```"):
        markdown = _strip_fence(markdown)
    return _without_time_ranges(markdown), "ollama"


def _stream_chat(model: str, messages: list[dict], on_progress: Callable[[int], None] | None) -> str:
    """Read Ollama's native chat stream. Thinking is off so answers are not delayed."""
    payload = json.dumps(
        {
            "model": model,
            "messages": messages,
            "stream": True,
            "think": False,
            "options": {"temperature": 0.2},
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
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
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
                if on_progress:
                    on_progress(min(95, int(100 * (1 - math.exp(-chars / 800)))))
            if event.get("done"):
                break
    return "".join(parts)


def save_markdown(markdown: str, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown, encoding="utf-8")
    return path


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
