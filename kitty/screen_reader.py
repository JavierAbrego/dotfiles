#!/usr/bin/env python3
"""Read aloud the prose that appears in kitty, skipping commands and output.

kitty launches this script in the background (see the `map` line in kitty.conf):

    screen_reader.py toggle <kitty-window-id>

The first press starts the reader; the next press stops it (and cuts the audio).
While it runs, it polls every visible pane (tmux panes of the active window of
attached sessions, and kitty windows of the active tab that do not run tmux),
finds the text blocks Claude Code prints with a leading marker and no tool
name after it, and speaks each new block once it is complete. Tool calls,
their output, tables and the input box are skipped. No AI is involved in the
parsing: it is a set of line rules.

Speech comes from Pocket TTS on the CPU, through the server pool of the `tts`
Claude skill (~/.claude/skills/tts/scripts/tts.py), sentence by sentence so the
first words play while the rest is still being synthesized.

While audio plays, the reader keeps touching ~/.cache/kitty-reader/speaking, so
the dictation plugin (voice_type.py) can ignore what the microphone hears.

Configuration (all optional) in ~/.config/kitty-reader.json:
  language   pocket-tts language (default "spanish")
  voice      pocket-tts voice (default: the tts skill default for the language)
  scope      "visible" (default) or "all" tmux panes
  poll       seconds between screen polls (default 0.6)
  speed      playback speed, pitch preserved with sox tempo (default 1.3; 1 = off)
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

STATE_DIR = Path.home() / ".cache" / "kitty-reader"
PID_FILE = STATE_DIR / "pid"
LOG_FILE = STATE_DIR / "log"
SPEAKING_FLAG = STATE_DIR / "speaking"
CONFIG_PATH = Path.home() / ".config" / "kitty-reader.json"
TTS_SCRIPT = Path.home() / ".claude" / "skills" / "tts" / "scripts" / "tts.py"
DEFAULTS = {"language": "spanish", "voice": None, "scope": "visible", "poll": 0.6, "speed": 1.3}
READING_COLOR = "#ebcb8b"

os.environ["PATH"] = os.pathsep.join(
    [os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin",
     "/Applications/kitty.app/Contents/MacOS"])

MARKERS = ("⏺", "●")
# "Bash(...)", "Read(...)", "Update(...)", "mcp__x__y(...)": a tool call, not prose.
TOOL_CALL = re.compile(r"^[A-Za-z][\w.:-]*\(")
BOX_CHARS = set("│┌┐└┘├┤┬┴┼─━═║╭╮╰╯")


def log(msg: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


def load_config() -> dict:
    try:
        return {**DEFAULTS, **json.loads(CONFIG_PATH.read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)


# ------------------------------------------------------------------ parsing

def extract_blocks(lines: list[str]) -> list[tuple[str, bool]]:
    """Prose blocks as (text, complete). A block is complete once something
    follows it (another marker, the input box, a prompt line), so a block
    that is still being printed at the bottom is not read yet."""
    blocks: list[tuple[str, bool]] = []
    current: list[str] | None = None

    def close(complete: bool) -> None:
        nonlocal current
        if current:
            text = "\n".join(current).strip()
            if text:
                blocks.append((text, complete))
        current = None

    for raw in lines:
        line = raw.rstrip()
        stripped = line.lstrip()
        if stripped.startswith(MARKERS):
            close(True)
            body = stripped[1:].strip()
            if body and not TOOL_CALL.match(body):
                current = [body]
            continue
        if current is None:
            continue
        if not line:
            current.append("")
            continue
        if not line.startswith("  ") or stripped.startswith("⎿"):
            close(True)  # input box, prompt, status line or tool output
            continue
        if "ctrl+o" in stripped or stripped.startswith("|") or any(c in BOX_CHARS for c in stripped):
            continue  # "(ctrl+o to expand)" notes and table rows
        current.append(stripped)
    close(False)
    return blocks


def speakable(text: str) -> str:
    """Markdown-ish terminal text to plain sentences."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"^(?:[-*•]|\d+[.)])\s+", "", line)  # list markers
        line = re.sub(r"^#+\s*", "", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)  # links
        line = re.sub(r"(\*\*|__|`)", "", line)  # bold and code marks
        line = re.sub(r"(?<!\w)\*([^*]+)\*(?!\w)", r"\1", line)  # *italic*
        line = re.sub(r"\s+·\s+summary$", "", line)
        line = line.replace("->", ", ").replace("→", ", ")
        if line and line[-1] not in ".!?:;,":
            line += "."
        out.append(line)
    return " ".join(out)


def sentences(text: str, limit: int = 220) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", text)
    result = []
    for p in parts:
        p = p.strip()
        while len(p) > limit:  # long sentence: cut at the last comma or space
            cut = max(p.rfind(", ", 0, limit), p.rfind("; ", 0, limit), p.rfind(": ", 0, limit))
            cut = cut if cut > 40 else p.rfind(" ", 0, limit)
            cut = cut if cut > 40 else limit
            result.append(p[:cut + 1].strip())
            p = p[cut + 1:].strip()
        if re.search(r"\w", p):
            result.append(p)
    return result


def block_key(text: str) -> str:
    return hashlib.sha1(" ".join(text.split()).encode()).hexdigest()


# ------------------------------------------------------------------ screen sources

class Screens:
    """Text of every pane the reader watches, keyed by a stable source id."""

    def __init__(self, scope: str):
        self.scope = scope
        self.kitten = shutil.which("kitten") or "kitten"
        listen = os.environ.get("KITTY_LISTEN_ON", "")
        self.fds = (int(listen[3:]),) if listen.startswith("fd:") else ()
        self.tmux = shutil.which("tmux")
        self.lock = threading.Lock()

    def rc(self, *args: str) -> str:
        with self.lock:
            p = subprocess.run([self.kitten, "@", *args], capture_output=True, text=True,
                               pass_fds=self.fds)
        if p.returncode:
            log(f"kitten @ {args[0]} failed: {p.stderr.strip()[:200]}")
        return p.stdout

    def kitty_windows(self) -> list[tuple[int, bool]]:
        """(window id, runs tmux) for the windows of each active tab."""
        try:
            data = json.loads(self.rc("ls") or "[]")
        except ValueError:
            return []
        found = []
        for os_window in data:
            for tab in os_window.get("tabs", []):
                if not tab.get("is_active"):
                    continue
                for w in tab.get("windows", []):
                    procs = w.get("foreground_processes", [])
                    runs_tmux = any(Path((p.get("cmdline") or [""])[0]).name.startswith("tmux")
                                    for p in procs)
                    found.append((w["id"], runs_tmux))
        return found

    def tmux_panes(self) -> list[str]:
        if not self.tmux:
            return []
        fmt = "#{pane_id} #{session_attached} #{window_active}"
        p = subprocess.run([self.tmux, "list-panes", "-a", "-F", fmt],
                           capture_output=True, text=True)
        panes = []
        for line in p.stdout.splitlines():
            pane, attached, active = line.split()
            if self.scope == "all" or (attached != "0" and active == "1"):
                panes.append(pane)
        return panes

    def snapshot(self) -> dict[str, list[str]]:
        texts: dict[str, list[str]] = {}
        uses_tmux = False
        for wid, runs_tmux in self.kitty_windows():
            if runs_tmux:
                uses_tmux = True
                continue
            texts[f"kitty:{wid}"] = self.rc("get-text", f"--match=id:{wid}",
                                            "--extent=screen").splitlines()
        if uses_tmux or self.scope == "all":
            for pane in self.tmux_panes():
                p = subprocess.run([self.tmux, "capture-pane", "-p", "-J", "-t", pane,
                                    "-S", "-300"], capture_output=True, text=True)
                texts[f"tmux:{pane}"] = p.stdout.splitlines()
        return texts

    def indicator(self, window_id: str, on: bool) -> None:
        color = READING_COLOR if on else "NONE"
        self.rc("set-tab-color", f"--match=window_id:{window_id}",
                f"active_fg={color}", f"inactive_fg={color}")


# ------------------------------------------------------------------ speech

def load_tts():
    """Import the tts skill as a module, forcing the local Pocket TTS engine."""
    os.environ["TTS_ENGINE"] = "pocket"
    os.environ.setdefault("TTS_INSTANCES", "2")
    spec = importlib.util.spec_from_file_location("tts_skill", TTS_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Speaker:
    """Synthesizes sentences in parallel and plays them in order."""

    def __init__(self, config: dict):
        self.tts = load_tts()
        self.language = self.tts.model_for(config["language"])
        self.voice = self.tts.resolve_voice(config["voice"], self.language)
        self.ports = self.tts.ensure_pool(self.language)
        self.speed = float(config["speed"])
        self.sox = shutil.which("sox")
        self.tmp = Path(tempfile.mkdtemp(prefix="kitty-reader-"))
        self.jobs: queue.Queue = queue.Queue()
        self.ready: dict[int, Path | None] = {}
        self.cond = threading.Condition()
        self.next_id = 0
        self.play_id = 0
        self.generation = 0
        self.player: subprocess.Popen | None = None
        self.stopped = False
        for port in self.ports:
            threading.Thread(target=self.synth_worker, args=(port,), daemon=True).start()
        threading.Thread(target=self.play_worker, daemon=True).start()
        log(f"tts ready: {self.language}/{self.voice} on ports {self.ports}")

    def say(self, text: str) -> None:
        for sentence in sentences(speakable(text)):
            with self.cond:
                job = (self.next_id, self.generation, sentence)
                self.next_id += 1
            self.jobs.put(job)

    def synth_worker(self, port: int) -> None:
        while not self.stopped:
            idx, gen, sentence = self.jobs.get()
            out = self.tmp / f"{idx:06d}.wav"
            try:
                self.tts.curl_tts(port, sentence, self.voice, out, True, self.language)
                self.speed_up(out)
            except Exception as e:  # noqa: BLE001 (keep reading the next sentences)
                log(f"tts failed for {sentence[:60]!r}: {e}")
                out = None
            with self.cond:
                self.ready[idx] = out if gen == self.generation else None
                self.cond.notify_all()

    def speed_up(self, wav: Path) -> None:
        """Pocket TTS has no speed option: stretch the clip, keeping the pitch."""
        if not self.sox or abs(self.speed - 1.0) < 0.01:
            return
        fast = wav.with_suffix(".fast.wav")
        r = subprocess.run([self.sox, str(wav), str(fast), "tempo", "-s", f"{self.speed:.2f}"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            fast.replace(wav)
        else:
            log(f"sox tempo failed: {r.stderr.strip()[:200]}")
            fast.unlink(missing_ok=True)

    def play_worker(self) -> None:
        player = shutil.which("afplay") or shutil.which("paplay") or shutil.which("aplay")
        while not self.stopped:
            with self.cond:
                while self.play_id not in self.ready and not self.stopped:
                    self.cond.wait()
                if self.stopped:
                    return
                wav = self.ready.pop(self.play_id)
                self.play_id += 1
            if not wav:
                continue
            try:
                self.player = subprocess.Popen([player, str(wav)])
                # refresh the flag while playing: the dictation plugin only
                # trusts a recent one, so a crashed reader never mutes it
                while self.player.poll() is None and not self.stopped:
                    SPEAKING_FLAG.touch()
                    time.sleep(0.5)
            finally:
                self.player = None
                wav.unlink(missing_ok=True)

    def stop(self) -> None:
        self.stopped = True
        with self.cond:
            self.generation += 1
            self.cond.notify_all()
        if self.player and self.player.poll() is None:
            self.player.terminate()
        SPEAKING_FLAG.unlink(missing_ok=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


# ------------------------------------------------------------------ main loop

def notify(title: str, body: str) -> None:
    log(f"{title}: {body}")
    if sys.platform == "darwin":
        script = f"display notification {json.dumps(body)} with title {json.dumps(title)}"
        subprocess.run(["osascript", "-e", script], capture_output=True)
    elif shutil.which("notify-send"):
        subprocess.run(["notify-send", title, body], capture_output=True)


def run(window_id: str) -> int:
    config = load_config()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    if not TTS_SCRIPT.exists():
        notify("kitty reader", f"tts skill not found at {TTS_SCRIPT}")
        return 1
    screens = Screens(config["scope"])
    screens.indicator(window_id, True)
    seen: set[str] = set()
    known_sources: set[str] = set()
    previous: dict[str, dict[str, str]] = {}
    speaker = None
    try:
        speaker = Speaker(config)  # may take a while on a cold start
        while not stop.is_set():
            for source, lines in screens.snapshot().items():
                blocks = extract_blocks(lines)
                if source not in known_sources:
                    # first look at this pane: what is already there is old
                    known_sources.add(source)
                    seen.update(block_key(t) for t, _ in blocks)
                    continue
                current = {}
                for text, complete in blocks:
                    key = block_key(text)
                    current[key] = text
                    stable = key in previous.get(source, {})
                    if complete and stable and key not in seen:
                        seen.add(key)
                        log(f"reading {len(text)} chars from {source}")
                        speaker.say(text)
                previous[source] = current
            stop.wait(float(config["poll"]))
    except SystemExit as e:
        notify("kitty reader", str(e))
        return 1
    finally:
        if speaker:
            speaker.stop()
        screens.indicator(window_id, False)
        log("stopped")
    return 0


def running_pid() -> int | None:
    try:
        pid = int(PID_FILE.read_text())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("toggle", "stop"):
        print(__doc__)
        return 2
    pid = running_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        return 0
    if sys.argv[1] == "stop":
        return 0
    if len(sys.argv) < 3:
        print("usage: screen_reader.py toggle <kitty-window-id>", file=sys.stderr)
        return 2
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))
    try:
        return run(sys.argv[2])
    finally:
        if running_pid() == os.getpid():
            PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
