#!/usr/bin/env python3
"""Push-to-talk dictation for kitty, backed by the inferencekey ASR workload.

kitty launches this script in the background (see the `map` line in kitty.conf):

    voice_type.py toggle <kitty-window-id>

The first press starts recording; the next press stops it. While recording,
sox splits the microphone stream at every pause, each finished segment is sent
to the Qwen3-ASR endpoint and the text is typed into the kitty window that was
active when recording started. No Enter is ever sent, so nothing runs on its own.

Configuration (all optional) lives in ~/.transcribe/config.json, shared with the
`transcribe` Claude skill: api_key, endpoint, model, language, plus the voice
keys below. Environment variables override it: TRANSCRIBE_API_KEY,
KITTY_VOICE_LANGUAGE.
"""
from __future__ import annotations

import array
import json
import os
import queue
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import wave
from pathlib import Path

STATE_DIR = Path.home() / ".cache" / "kitty-voice"
PID_FILE = STATE_DIR / "pid"
LOG_FILE = STATE_DIR / "log"
CONFIG_PATH = Path.home() / ".transcribe" / "config.json"
# Touched every 0.5 s while the screen reader plugin (screen_reader.py) plays audio.
READER_SPEAKING = Path.home() / ".cache" / "kitty-reader" / "speaking"
# PID of the running screen reader; SIGUSR1 tells it the user started talking.
READER_PID = Path.home() / ".cache" / "kitty-reader" / "pid"
FALLBACK_CONFIGS = [Path.home() / ".masterclass" / "config.json",
                    Path.home() / ".modelaisearch" / "config.json"]

DEFAULTS = {
    "endpoint": "https://cloud.inferencekey.com/endpoint/gpu-workloads/"
                "qwen3-asr-sglang-nvidia/v1/audio/transcriptions",
    "model": "qwen3-asr",
    "language": "",              # empty = let the model detect it
    "voice_silence_seconds": 0.7,  # pause that closes a segment
    "voice_threshold": 0.015,      # RMS (fraction of full scale) that counts as voice
    "voice_min_seconds": 2.5,      # shorter clips wait for the next pause (ASR needs context)
    "voice_max_segment_seconds": 25,
    "voice_max_seconds": 600,      # safety stop if the second press never comes
    "voice_mute_while_reader_speaks": True,  # drop segments heard while the reader talks
    # Barge-in: talking over the reader stops it. While it plays, only a voice
    # this loud (RMS, fraction of full scale) for this long counts as the user,
    # so the reader audio leaking from the speakers does not trigger it.
    # Saying one of these as the last word of a phrase presses Enter after
    # typing the rest ("haz el commit. Enter."). Compared without accents.
    "voice_enter_words": ["enter", "intro", "entree"],
    "voice_barge_in": True,
    "voice_barge_in_threshold": 0.05,
    "voice_barge_in_ms": 250,
    "request_timeout": 60,
}
RECORDING_COLOR = "#bf616a"
SAMPLE_RATE = 16000

# GUI apps on macOS do not inherit the shell PATH.
os.environ["PATH"] = os.pathsep.join(
    [os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin",
     "/Applications/kitty.app/Contents/MacOS"])


def log(msg: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


def reader_speaking() -> bool:
    """True while the screen reader plays audio (it refreshes the flag every 0.5 s)."""
    try:
        return time.time() - READER_SPEAKING.stat().st_mtime < 1.5
    except OSError:
        return False


def split_enter(text: str, enter_words: list[str]) -> tuple[str, bool]:
    """("Haz el commit. Enter.", ["enter"]) -> ("Haz el commit.", True).
    Only the last word counts, so "enter" inside a sentence is just text."""
    words = text.split()
    if not words:
        return text, False
    last = unicodedata.normalize("NFKD", words[-1]).encode("ascii", "ignore").decode()
    last = re.sub(r"[^\w]", "", last).lower()
    if last not in {w.lower() for w in enter_words}:
        return text, False
    return " ".join(words[:-1]).rstrip(" ,;:"), True


def interrupt_reader() -> bool:
    """Tells the screen reader (if it runs) that the user started talking."""
    try:
        os.kill(int(READER_PID.read_text()), signal.SIGUSR1)
        return True
    except (OSError, ValueError):
        return False


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def load_config() -> dict:
    config = {**DEFAULTS, **read_json(CONFIG_PATH)}
    key = os.environ.get("TRANSCRIBE_API_KEY", "")
    for path in [CONFIG_PATH, *FALLBACK_CONFIGS]:
        key = key or read_json(path).get("api_key", "")
    config["api_key"] = key
    config["language"] = os.environ.get("KITTY_VOICE_LANGUAGE", config["language"])
    return config


# ------------------------------------------------------------------ kitty

class Kitty:
    """Remote control through the socket kitty hands to `launch --allow-remote-control`."""

    def __init__(self, window_id: str):
        self.window_id = window_id
        self.kitten = shutil.which("kitten") or "kitten"
        listen = os.environ.get("KITTY_LISTEN_ON", "")
        self.fds = (int(listen[3:]),) if listen.startswith("fd:") else ()
        self.lock = threading.Lock()

    def rc(self, *args: str, stdin: str | None = None) -> None:
        with self.lock:
            proc = subprocess.run([self.kitten, "@", *args], input=stdin, text=True,
                                  pass_fds=self.fds, capture_output=True)
        if proc.returncode:
            log(f"kitten @ {args[0]} failed: {proc.stderr.strip()[:200]}")

    def type_text(self, text: str) -> None:
        self.rc("send-text", f"--match=id:{self.window_id}", "--stdin", stdin=text)

    def press_enter(self) -> None:
        self.rc("send-key", f"--match=id:{self.window_id}", "enter")

    def recording(self, on: bool) -> None:
        color = RECORDING_COLOR if on else "NONE"
        self.rc("set-tab-color", f"--match=window_id:{self.window_id}",
                f"active_bg={color}", f"inactive_bg={color}")
        try:  # frame around the window: visible even with the tab bar hidden
            import indicator
            indicator.update(self.rc, self.window_id, dictation=on)
        except Exception as e:  # noqa: BLE001 (the frame is cosmetic)
            log(f"indicator failed: {e}")


def notify(title: str, body: str) -> None:
    log(f"{title}: {body}")
    if sys.platform == "darwin":
        script = f"display notification {json.dumps(body)} with title {json.dumps(title)}"
        subprocess.run(["osascript", "-e", script], capture_output=True)
    elif shutil.which("notify-send"):
        subprocess.run(["notify-send", title, body], capture_output=True)


# ------------------------------------------------------------------ ASR

def transcribe(config: dict, wav: Path) -> str:
    boundary = uuid.uuid4().hex
    fields = {"model": config["model"]}
    if config["language"]:
        fields["language"] = config["language"]
    body = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in fields.items())
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
             f'filename="{wav.name}"\r\nContent-Type: audio/wav\r\n\r\n').encode()
    body += wav.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    last = ""
    for attempt in range(3):
        req = urllib.request.Request(config["endpoint"], data=body, method="POST", headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=config["request_timeout"]) as resp:
                return json.loads(resp.read()).get("text", "").strip()
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {e.read()[:200].decode(errors='replace')}"
            if e.code in (400, 401, 403, 404, 413):
                break
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            last = str(e)
        time.sleep(1 + attempt)
    raise RuntimeError(last)


# ------------------------------------------------------------------ recorder

class Segmenter:
    """Cuts a 16 kHz mono 16-bit PCM stream at pauses, keeping the silence.

    The ASR is much more accurate when a clip keeps its natural pauses, so
    nothing is trimmed: each segment runs from a short pre-roll before the
    first voiced frame up to the end of the pause that closes it.
    """

    FRAME = SAMPLE_RATE * 30 // 1000  # 30 ms

    def __init__(self, config: dict, emit, on_barge_in=None):
        self.emit = emit
        self.on_barge_in = on_barge_in
        self.barge_threshold = float(config["voice_barge_in_threshold"]) * 32768
        self.barge_frames = max(1, int(float(config["voice_barge_in_ms"]) / 30))
        self.reader_active = False  # set by the session before each feed
        self.loud_run = 0
        self.peak_while_reader = 0.0  # logged to tune voice_barge_in_threshold
        self.threshold = float(config["voice_threshold"]) * 32768
        self.pause_frames = int(float(config["voice_silence_seconds"]) * 1000 / 30)
        self.min_frames = int(float(config["voice_min_seconds"]) * 1000 / 30)
        self.max_frames = int(float(config["voice_max_segment_seconds"]) * 1000 / 30)
        self.preroll = 10  # 0.3 s kept before the first voiced frame
        self.pending = b""
        self.tainted = False  # the segment overlaps reader audio
        self.frames: list[bytes] = []
        self.voiced = 0
        self.silent_run = 0

    def feed(self, data: bytes) -> None:
        self.pending += data
        size = self.FRAME * 2
        while len(self.pending) >= size:
            frame, self.pending = self.pending[:size], self.pending[size:]
            self._frame(frame)

    def _frame(self, frame: bytes) -> None:
        samples = array.array("h", frame)
        rms = (sum(s * s for s in samples) / len(samples)) ** 0.5
        self.frames.append(frame)
        if self.reader_active and self.on_barge_in:
            self.peak_while_reader = max(self.peak_while_reader, rms / 32768)
            self.loud_run = self.loud_run + 1 if rms >= self.barge_threshold else 0
            if self.loud_run >= self.barge_frames:
                # the user is talking over the reader: stop it and start a
                # clean segment at the beginning of that loud run
                self.on_barge_in()
                keep = self.loud_run + self.preroll
                self.frames = self.frames[-keep:]
                self.voiced, self.silent_run, self.loud_run = self.loud_run, 0, 0
                self.tainted = False
                self.reader_active = False
                return
        else:
            self.loud_run = 0
        if rms >= self.threshold:
            self.voiced += 1
            self.silent_run = 0
        elif not self.voiced:
            del self.frames[:-self.preroll]  # still waiting for speech
            return
        else:
            self.silent_run += 1
        long_enough = len(self.frames) >= self.min_frames
        if (self.silent_run >= self.pause_frames and long_enough) or len(self.frames) >= self.max_frames:
            self.flush()

    def flush(self) -> None:
        if self.voiced >= 8 and not self.tainted:  # at least ~0.25 s of voice
            self.emit(b"".join(self.frames))
        elif self.voiced:  # leave a trace: a lost phrase is otherwise invisible
            why = "heard while the reader spoke" if self.tainted else "too little voice"
            log(f"segment dropped ({why}): {len(self.frames) * 30 / 1000:.1f}s, "
                f"{self.voiced * 30 / 1000:.2f}s voiced")
        self.frames, self.voiced, self.silent_run = [], 0, 0
        self.tainted = False


def write_wav(path: Path, pcm: bytes) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return path


class Session:
    def __init__(self, window_id: str):
        self.config = load_config()
        self.kitty = Kitty(window_id)
        self.tmp = Path(tempfile.mkdtemp(prefix="kitty-voice-"))
        self.segments: queue.Queue[Path | None] = queue.Queue()
        self.stop = threading.Event()
        self.failed = False
        self.count = 0
        self.barge_cooldown = 0.0

    def sox_command(self) -> list[str]:
        return ["sox", "-q", "-d", "-c", "1", "-r", str(SAMPLE_RATE), "-b", "16",
                "-e", "signed-integer", "-t", "raw", "-"]

    def barge_in(self) -> None:
        """The user talks over the reader: stop it, and for a moment ignore its
        speaking flag (it lags by up to 1.5 s) so this segment is kept."""
        self.barge_cooldown = time.monotonic() + 2.0
        if interrupt_reader():
            log("barge-in: reader interrupted")

    def emit(self, pcm: bytes) -> None:
        self.count += 1
        self.segments.put(write_wav(self.tmp / f"seg{self.count:04d}.wav", pcm))

    def worker(self) -> None:
        """Transcribe segments in order and type them into the window."""
        while (wav := self.segments.get()) is not None:
            # the language can change while dictating (voice_language.py)
            self.config["language"] = load_config()["language"]
            try:
                text = transcribe(self.config, wav)
            except RuntimeError as e:
                if not self.failed:
                    notify("kitty voice", f"ASR failed: {e}")
                self.failed = True
                continue
            text = " ".join(text.split())
            log(f"{wav.name}: {len(text.split())} words")
            text, enter = split_enter(text, self.config["voice_enter_words"])
            if text:
                self.kitty.type_text(text if enter else text + " ")
            if enter:
                log("voice command: enter")
                self.kitty.press_enter()

    def run(self) -> int:
        if not self.config["api_key"]:
            notify("kitty voice", "No ASR API key: run `transcribe.py key set` "
                                  "or set api_key in ~/.transcribe/config.json")
            return 1
        if not shutil.which("sox"):
            notify("kitty voice", "sox not found: brew install sox")
            return 1
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda *_: self.stop.set())
        sox = subprocess.Popen(self.sox_command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        worker = threading.Thread(target=self.worker)
        worker.start()
        barge_in = bool(self.config["voice_barge_in"])
        segmenter = Segmenter(self.config, self.emit, self.barge_in if barge_in else None)
        if barge_in:
            interrupt_reader()  # starting to dictate means the user wants to talk
        self.kitty.recording(True)
        log(f"recording into window {self.kitty.window_id}")
        deadline = time.monotonic() + float(self.config["voice_max_seconds"])
        fd = sox.stdout.fileno()
        mute_reader = bool(self.config["voice_mute_while_reader_speaks"])
        try:
            kitty_pid = os.getppid()  # launched with exec: the parent is kitty
            while not self.stop.is_set() and time.monotonic() < deadline:
                if os.getppid() != kitty_pid:  # kitty quit: never keep the mic
                    log("kitty is gone, stopping")
                    break
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    continue
                data = os.read(fd, 9600)
                if not data:  # sox exited
                    break
                speaking = reader_speaking() and time.monotonic() > self.barge_cooldown
                if speaking and not segmenter.reader_active:
                    segmenter.peak_while_reader = 0.0
                elif segmenter.reader_active and not speaking and segmenter.peak_while_reader:
                    log(f"mic peak while the reader played: {segmenter.peak_while_reader:.3f}")
                segmenter.reader_active = speaking
                if mute_reader and speaking:
                    segmenter.tainted = True
                segmenter.feed(data)
        finally:
            self.kitty.recording(False)
            if sox.poll() is None:
                sox.terminate()
                try:
                    sox.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    sox.kill()
            elif sox.returncode:
                err = sox.stderr.read().decode(errors="replace").strip()[:200]
                notify("kitty voice", f"sox failed: {err}")
            segmenter.flush()
            self.segments.put(None)
            worker.join()
            shutil.rmtree(self.tmp, ignore_errors=True)
            log("stopped")
        return 0


# ------------------------------------------------------------------ entry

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
        # a session stuck in shutdown (e.g. waiting on the ASR after kitty
        # restarted) would keep the pid file forever and swallow every toggle
        for _ in range(50):
            time.sleep(0.1)
            if running_pid() != pid:
                return 0
        log(f"session {pid} ignored SIGTERM, killing it")
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
        PID_FILE.unlink(missing_ok=True)
        return 0
    if sys.argv[1] == "stop":
        return 0
    if len(sys.argv) < 3:
        print("usage: voice_type.py toggle <kitty-window-id>", file=sys.stderr)
        return 2
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))
    try:
        return Session(sys.argv[2]).run()
    finally:
        if running_pid() == os.getpid():
            PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
