"""micAI launcher for Windows and macOS.

    Windows: double-click micAI.bat, or run `py start.py`
    macOS:   run `python3 start.py` in Terminal

On first run it creates .venv, installs requirements.txt, and copies
.env.example to .env. Then it starts app.py and opens http://127.0.0.1:7860/.
Closing this window stops micAI.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
VENV_PY = VENV / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
REQUIREMENTS = ROOT / "requirements.txt"
INSTALL_STAMP = VENV / ".requirements.sha256"
URL = "http://127.0.0.1:7860/"
OLLAMA_URL = "http://127.0.0.1:11434/api/tags"

# Ignore system proxy settings so the local check is not routed elsewhere.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def log(message: str) -> None:
    print(f"[micAI] {message}", flush=True)


def _answers(url: str) -> bool:
    try:
        with _OPENER.open(url, timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_env_file() -> None:
    env, example = ROOT / ".env", ROOT / ".env.example"
    if not env.exists() and example.exists():
        shutil.copyfile(example, env)
        log(".env を作成しました。必要ならテキストエディタで変更してください。")


def ensure_venv() -> None:
    if not VENV_PY.exists():
        log("実行環境を作っています（初回のみ）。")
        subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)

    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()
    if INSTALL_STAMP.exists() and INSTALL_STAMP.read_text(encoding="utf-8").strip() == digest:
        return
    log("必要なパッケージを入れています。数分かかることがあります。")
    subprocess.run([str(VENV_PY), "-m", "pip", "install", "-r", str(REQUIREMENTS)], check=True)
    INSTALL_STAMP.write_text(digest, encoding="utf-8")


def check_ollama() -> None:
    if not _answers(OLLAMA_URL):
        log("Ollama が起動していません。要約するには Ollama を起動してください。")


def open_when_ready() -> None:
    for _ in range(180):
        if _answers(URL):
            webbrowser.open(URL)
            return
        time.sleep(1)


def main() -> int:
    open_browser = "--no-browser" not in sys.argv

    if sys.version_info < (3, 10):
        log(
            f"Python {sys.version_info.major}.{sys.version_info.minor} です。"
            "推奨は 3.10 以上です（Homebrew なら `brew install python@3.12`）。"
        )

    if _answers(URL):
        log(f"micAI は起動済みです。{URL} を開きます。")
        if open_browser:
            webbrowser.open(URL)
        return 0

    try:
        ensure_env_file()
        ensure_venv()
    except subprocess.CalledProcessError as exc:
        log(f"セットアップに失敗しました（終了コード {exc.returncode}）。上のメッセージを確認してください。")
        return 1

    check_ollama()
    if open_browser:
        threading.Thread(target=open_when_ready, daemon=True).start()

    log(f"起動しています。画面は {URL} です。この画面を閉じると micAI も止まります。")
    code = subprocess.call([str(VENV_PY), "app.py"], cwd=ROOT)
    if code != 0:
        log(f"micAI が終了しました（終了コード {code}）。")
    return code


if __name__ == "__main__":
    sys.exit(main())
