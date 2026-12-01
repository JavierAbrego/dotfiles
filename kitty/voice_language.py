#!/usr/bin/env python3
"""Cycles the language of both voice plugins and announces it aloud.

kitty runs it on cmd+shift+m (see kitty.conf):

    voice_language.py next          # es -> en -> fr -> es
    voice_language.py set <code>    # es, en or fr
    voice_language.py choose        # pick it in a macOS dialog (ctrl+shift+,)

It writes the dictation language (~/.transcribe/config.json) and the reader
language (~/.config/kitty-reader.json), tells a running reader to reload
(SIGUSR2), says "the language has been changed to ..." in the new language
with Pocket TTS, and stops the TTS servers of the other languages so their
models do not pile up in memory.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# code: (ASR language, Pocket TTS language, announcement, name)
# The announcements are said aloud, so each one is in its own language.
LANGUAGES = {
    "es": ("es", "spanish", "El idioma se ha cambiado a español.", "Español"),
    "en": ("en", "english", "The language has been changed to English.", "English"),
    "fr": ("fr", "french", "La langue a été changée en français.", "Français"),
}
ORDER = ["es", "en", "fr"]

DICTATION_CONFIG = Path.home() / ".transcribe" / "config.json"
READER_CONFIG = Path.home() / ".config" / "kitty-reader.json"
READER_PID = Path.home() / ".cache" / "kitty-reader" / "pid"
SPEAKING_FLAG = Path.home() / ".cache" / "kitty-reader" / "speaking"
LOG_FILE = Path.home() / ".cache" / "kitty-reader" / "log"
TTS_SCRIPT = Path.home() / ".claude" / "skills" / "tts" / "scripts" / "tts.py"

os.environ["PATH"] = os.pathsep.join(
    [os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin"])


def log(msg: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(f"{time.strftime('%H:%M:%S')} language: {msg}\n")


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_json(path: Path, data: dict, private: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    if private:  # the dictation config holds the API key
        tmp.chmod(0o600)
    tmp.replace(path)


def current_code() -> str:
    lang = str(read_json(DICTATION_CONFIG).get("language", "es")).lower()
    for code, (asr, tts_lang, _, _) in LANGUAGES.items():
        if lang in (code, asr, tts_lang):
            return code
    return "es"


def applescript_str(text: str) -> str:
    """An AppleScript string literal (it has no \\uXXXX escapes, so keep the
    accents as they are)."""
    return json.dumps(text, ensure_ascii=False)


def notify(title: str, body: str) -> None:
    if sys.platform == "darwin":
        script = f"display notification {applescript_str(body)} with title {applescript_str(title)}"
        subprocess.run(["osascript", "-e", script], capture_output=True)


def choose(current: str) -> str | None:
    """Asks for the language in a native macOS list dialog, with the current
    one selected. None when cancelled."""
    names = [LANGUAGES[c][3] for c in ORDER]
    script = (f"choose from list {{{', '.join(applescript_str(n) for n in names)}}} "
              f"with title \"Voice language\" with prompt \"Dictation and reader language:\" "
              f"default items {{{applescript_str(LANGUAGES[current][3])}}}")
    # activate first so the dialog shows up in front of kitty
    p = subprocess.run(["osascript", "-e", "tell application \"System Events\"",
                        "-e", "activate", "-e", script, "-e", "end tell"],
                       capture_output=True, text=True)
    picked = p.stdout.strip()
    return next((c for c in ORDER if LANGUAGES[c][3] == picked), None)


def load_tts():
    os.environ["TTS_ENGINE"] = "pocket"
    os.environ.setdefault("TTS_INSTANCES", "2")
    spec = importlib.util.spec_from_file_location("tts_skill", TTS_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def announce(tts, language: str, text: str, speed: float) -> None:
    """Says `text` with Pocket TTS, refreshing the reader's speaking flag so
    the dictation plugin ignores what the microphone hears meanwhile."""
    model = tts.model_for(language)
    voice = tts.resolve_voice(None, model)
    port = tts.ensure_pool(model)[0]  # cold start of a language: ~20 s
    with tempfile.TemporaryDirectory(prefix="kitty-language-") as tmp:
        wav = Path(tmp) / "announce.wav"
        tts.curl_tts(port, text, voice, wav, True, model)
        sox = shutil.which("sox")
        if sox and abs(speed - 1.0) > 0.01:
            fast = Path(tmp) / "fast.wav"
            if subprocess.run([sox, str(wav), str(fast), "tempo", "-s", f"{speed:.2f}"],
                              capture_output=True).returncode == 0:
                wav = fast
        player = subprocess.Popen([shutil.which("afplay") or "afplay", str(wav)])
        while player.poll() is None:
            SPEAKING_FLAG.parent.mkdir(parents=True, exist_ok=True)
            SPEAKING_FLAG.touch()
            time.sleep(0.5)


def stop_other_pools(tts, keep: str) -> None:
    keep_model = tts.model_for(keep)
    running = {lang for lang in (tts.model_for(t) for _, t, _, _ in LANGUAGES.values())
               if tts.pool(lang)}
    for lang in running - {keep_model}:
        subprocess.run([sys.executable, str(TTS_SCRIPT), "down", "--language", lang],
                       capture_output=True)
        log(f"stopped the {lang} voice servers")


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("next", "set", "choose"):
        print(__doc__)
        return 2
    if sys.argv[1] == "set":
        code = sys.argv[2] if len(sys.argv) > 2 else ""
        if code not in LANGUAGES:
            print(f"unknown language {code!r}; use one of {', '.join(ORDER)}", file=sys.stderr)
            return 2
    elif sys.argv[1] == "choose":
        code = choose(current_code())
        if code is None:  # cancelled
            return 0
    else:
        code = ORDER[(ORDER.index(current_code()) + 1) % len(ORDER)]
    asr, tts_lang, announcement, name = LANGUAGES[code]

    dictation = read_json(DICTATION_CONFIG)
    dictation["language"] = asr
    write_json(DICTATION_CONFIG, dictation, private=True)
    reader = read_json(READER_CONFIG)
    reader["language"] = tts_lang
    write_json(READER_CONFIG, reader, private=False)
    log(f"switched to {code}")
    notify("Voice language", name)

    if not TTS_SCRIPT.exists():
        notify("Voice language", f"tts skill not found at {TTS_SCRIPT}")
        return 1
    tts = load_tts()
    try:
        announce(tts, tts_lang, announcement, float(reader.get("speed", 1.5)))
    except Exception as e:  # noqa: BLE001 (the switch itself is already done)
        log(f"announcement failed: {e}")
    try:
        os.kill(int(READER_PID.read_text()), signal.SIGUSR2)  # reader: reload
        log("reader told to reload")
    except (OSError, ValueError):
        pass
    stop_other_pools(tts, tts_lang)
    return 0


if __name__ == "__main__":
    sys.exit(main())
