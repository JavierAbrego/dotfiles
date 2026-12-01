#!/usr/bin/env python3
"""Records a call (microphone + computer audio) and transcribes it live.

kitty runs it on ctrl+shift+c (see kitty.conf):

    call_record.py toggle <kitty-window-id>   # first press starts, next stops;
                                              # starting types the `live` command
                                              # into the window, without Enter
    call_record.py retry [session-dir ...]    # transcribe what failed earlier
    call_record.py status                     # sessions with pending segments
    call_record.py live [session-dir]         # follow the transcript as it grows

The capture helper (call_capture.swift, built on first use) delivers two
tracks: the microphone ("me") and everything the computer plays ("others":
the other side of a call, music, a video...). Each track is saved whole as a
WAV, cut at pauses, and every piece goes to the inferencekey ASR endpoint
while the call goes on, so the transcript is ready when it ends.

The audio is always kept. When the ASR cannot be reached (for example from
the VPN) the pieces stay pending on disk, recording goes on, the endpoint is
tried again every `offline_retry_seconds`, and `retry` finishes the job later.
A device change (other headphones, a new microphone) or a dropped stream
makes the helper reopen the capture; if the helper dies it is relaunched.

Each session lives in <output_dir>/<date>_<time>/:
    me.wav, others.wav   the full tracks, aligned in time
    segments/            the pieces not transcribed yet
    segments.json        every piece: track, start, end, status, text
    transcript.md        the transcript in time order, rebuilt as it grows

Configuration: ~/.config/kitty-call.json (output_dir, offline_retry_seconds,
request_timeout, language). The ASR key and endpoint come from the dictation
config (~/.transcribe/config.json). The language follows the dictation one
by default (pick it with ctrl+shift+, before the call).
"""
from __future__ import annotations

import json
import os
import queue
import select
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import voice_type  # noqa: E402 (reuses its segmenter, ASR client and config)

HERE = Path(__file__).resolve().parent
STATE_DIR = Path.home() / ".cache" / "kitty-call"
PID_FILE = STATE_DIR / "pid"
LOG_FILE = STATE_DIR / "log"
HELPER_SOURCE = HERE / "call_capture.swift"
HELPER_BIN = STATE_DIR / "call-capture"
CONFIG_PATH = Path.home() / ".config" / "kitty-call.json"
DEFAULTS = {
    "output_dir": "~/Documents/call-transcripts",
    "offline_retry_seconds": 30,  # wait this long after a failure before trying again
    "request_timeout": 20,        # per ASR request; the VPN case fails fast
    # "dictation": follow the dictation language (ctrl+shift+,), or a code
    # such as "es" or "en". A forced language makes the model translate speech
    # in other languages. "auto" lets the ASR detect each piece: right for
    # English, but Qwen3-ASR garbles Spanish that way (tested 2026-12-01).
    "language": "dictation",
}
LIVE_COMMAND = "python3 ~/dotfiles/kitty/call_record.py live"
RECORDING_COLOR = "#b48ead"  # nord purple, as the frame
RATE = voice_type.SAMPLE_RATE
TRACKS = {0: "me", 1: "others"}
# Speaker labels in the transcript, in the transcription language.
LABELS = {
    "es": {"me": "Yo", "others": "Otros"},
    "en": {"me": "Me", "others": "Others"},
    "fr": {"me": "Moi", "others": "Autres"},
}
# Segmenting tuned for conversation rather than dictation: a slightly longer
# pause closes a piece, and nothing is muted while the reader speaks.
SEGMENTER = {"voice_silence_seconds": 0.9, "voice_min_seconds": 3.0,
             "voice_max_segment_seconds": 25, "voice_threshold": 0.012,
             "voice_barge_in_threshold": 1.0, "voice_barge_in_ms": 250}

os.environ["PATH"] = os.pathsep.join(
    [os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin",
     "/Applications/kitty.app/Contents/MacOS"])


def log(msg: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


def notify(title: str, body: str) -> None:
    log(f"{title}: {body}")
    if sys.platform == "darwin":
        quote = lambda s: json.dumps(s, ensure_ascii=False)  # noqa: E731
        subprocess.run(["osascript", "-e",
                        f"display notification {quote(body)} with title {quote(title)}"],
                       capture_output=True)


def load_config() -> dict:
    config = {**DEFAULTS, **voice_type.read_json(CONFIG_PATH)}
    config["output_dir"] = Path(os.path.expanduser(config["output_dir"]))
    return config


def asr_config(config: dict) -> dict:
    asr = voice_type.load_config()  # re-read: the language may change mid-call
    asr["request_timeout"] = float(config["request_timeout"])
    language = str(config.get("language") or "auto")
    if language == "auto":
        asr["language"] = ""  # voice_type.transcribe sends no language field
    elif language != "dictation":
        asr["language"] = language
    return asr


def clock(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


# ------------------------------------------------------------------ files

class GrowingWav:
    """A 16 kHz mono 16-bit WAV written as it grows. The header is rewritten
    every few seconds, so a crash leaves a playable file (fix_wav repairs the
    rest)."""

    def __init__(self, path: Path):
        self.path = path
        self.f = path.open("wb")
        self.samples = 0
        self.synced = 0.0
        self._header()

    def _header(self) -> None:
        data = self.samples * 2
        self.f.seek(0)
        self.f.write(b"RIFF" + struct.pack("<I", 36 + data) + b"WAVEfmt "
                     + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
                     + b"data" + struct.pack("<I", data))
        self.f.seek(0, os.SEEK_END)

    def write(self, pcm: bytes) -> None:
        self.f.write(pcm)
        self.samples += len(pcm) // 2
        if time.monotonic() - self.synced > 5:
            self.sync()

    def sync(self) -> None:
        self._header()
        self.f.flush()
        self.synced = time.monotonic()

    def close(self) -> None:
        self.sync()
        self.f.close()


def fix_wav(path: Path) -> None:
    """Makes the header of a WAV written by GrowingWav match its size."""
    size = path.stat().st_size
    if size < 44:
        return
    with path.open("r+b") as f:
        f.seek(4)
        f.write(struct.pack("<I", size - 8))
        f.seek(40)
        f.write(struct.pack("<I", size - 44))


class Segments:
    """segments.json and transcript.md of one session. Thread safe."""

    def __init__(self, directory: Path):
        self.dir = directory
        self.file = directory / "segments.json"
        self.lock = threading.Lock()
        try:
            self.items: list[dict] = json.loads(self.file.read_text())
        except (OSError, ValueError):
            self.items = []

    def add(self, item: dict) -> None:
        with self.lock:
            self.items.append(item)
            self._save()

    def update(self, item: dict, **changes) -> None:
        with self.lock:
            item.update(changes)
            self._save()

    def save(self) -> None:
        with self.lock:
            self._save()

    def pending(self) -> list[dict]:
        with self.lock:
            return [i for i in self.items if i["status"] == "pending"]

    def _save(self) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, indent=1, ensure_ascii=False) + "\n")
        tmp.replace(self.file)
        self._transcript()

    def _transcript(self) -> None:
        language = voice_type.load_config().get("language") or "es"
        labels = LABELS.get(language[:2], LABELS["en"])
        items = sorted(self.items, key=lambda i: i["start"])
        pending = sum(i["status"] == "pending" for i in items)
        lines = [f"# {self.dir.name}", ""]
        if pending:
            lines += [f"> {pending} pending segment(s): run `call_record.py retry {self.dir}`", ""]
        speaker = None
        for item in items:
            label = labels[item["track"]]
            if item["status"] == "pending":
                text = "[pending transcription]"
            elif not item.get("text"):
                continue
            else:
                text = item["text"]
            if label != speaker:
                lines += ["", f"**{label}** [{clock(item['start'])}]"]
                speaker = label
            lines.append(text)
        tmp = self.dir / "transcript.md.tmp"
        tmp.write_text("\n".join(lines).strip() + "\n")
        tmp.replace(self.dir / "transcript.md")


# ------------------------------------------------------------------ transcription

class Transcriber:
    """Sends pieces to the ASR in order. When the endpoint cannot be reached
    the pieces stay pending and only one try is made per retry window, so a
    long call through the VPN does not wait on timeouts."""

    def __init__(self, config: dict, segments: Segments):
        self.config = config
        self.segments = segments
        self.queue: queue.Queue[dict | None] = queue.Queue()
        self.offline_until = 0.0
        self.offline = False
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        while (item := self.queue.get()) is not None:
            if item["status"] != "pending":
                continue  # queued twice (live and as backlog): already done
            if time.monotonic() < self.offline_until:
                continue  # stays pending; picked up again by retry_pending
            if self.transcribe(item) and self.offline:
                self.offline = False
                notify("Call recorder", "ASR reachable again: transcribing the backlog")
                for old in self.segments.pending():
                    self.queue.put(old)

    def transcribe(self, item: dict) -> bool:
        wav = self.segments.dir / item["file"]
        try:
            text = voice_type.transcribe(asr_config(self.config), wav)
        except RuntimeError as e:
            self.segments.update(item, error=str(e)[:200])
            self.offline_until = time.monotonic() + float(self.config["offline_retry_seconds"])
            if not self.offline:
                self.offline = True
                notify("Call recorder", "ASR unreachable: still recording, "
                                        "the transcription will be done later")
            log(f"{item['file']}: ASR failed: {e}")
            return False
        self.segments.update(item, status="done", text=" ".join(text.split()), error=None)
        wav.unlink(missing_ok=True)  # the full track keeps the audio
        return True

    def retry_pending(self) -> None:
        """Called periodically: once the retry window passes, try the oldest
        pending piece; success brings the rest along (see run)."""
        if self.offline and time.monotonic() >= self.offline_until:
            pending = self.segments.pending()
            if pending:
                self.queue.put(pending[0])


# ------------------------------------------------------------------ capture

def build_helper() -> Path:
    if HELPER_BIN.exists() and HELPER_BIN.stat().st_mtime >= HELPER_SOURCE.stat().st_mtime:
        return HELPER_BIN
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log("building the capture helper")
    tmp = HELPER_BIN.with_suffix(".tmp")
    p = subprocess.run(["swiftc", "-O", "-swift-version", "5", str(HELPER_SOURCE), "-o", str(tmp)],
                       capture_output=True, text=True)
    if p.returncode:
        raise SystemExit(f"cannot build the capture helper: {p.stderr.strip()[:300]}")
    tmp.replace(HELPER_BIN)
    return HELPER_BIN


class Track:
    """One audio track: the full WAV plus the segmenter. Gaps in the stream
    (a restart of the capture, a silent system output that sends nothing) are
    filled with silence, so both tracks stay aligned with the wall clock."""

    def __init__(self, name: str, session: "Session"):
        self.name = name
        self.session = session
        self.wav = GrowingWav(session.dir / f"{name}.wav")
        self.segmenter = voice_type.Segmenter({**SEGMENTER}, self.emit)
        self.fed = 0  # samples given to the segmenter
        self.count = 0

    def feed(self, pcm: bytes) -> None:
        self.wav.write(pcm)
        self.fed += len(pcm) // 2
        self.segmenter.feed(pcm)

    def pad_to(self, seconds: float) -> None:
        missing = int(seconds * RATE) - self.wav.samples
        if missing > RATE // 2:  # only real gaps, not the normal delivery jitter
            self.feed(b"\x00\x00" * missing)

    def emit(self, pcm: bytes) -> None:
        end = (self.fed - len(self.segmenter.pending) // 2) / RATE
        start = end - len(pcm) / 2 / RATE
        self.count += 1
        name = f"segments/{self.name}-{self.count:05d}.wav"
        voice_type.write_wav(self.session.dir / name, pcm)
        item = {"file": name, "track": self.name, "start": round(start, 2),
                "end": round(end, 2), "status": "pending"}
        self.session.segments.add(item)
        self.session.transcriber.queue.put(item)


class Session:
    def __init__(self, window_id: str):
        self.config = load_config()
        self.window_id = window_id
        self.kitty = voice_type.Kitty(window_id)
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.dir = self.config["output_dir"] / stamp
        (self.dir / "segments").mkdir(parents=True)
        self.segments = Segments(self.dir)
        self.transcriber = Transcriber(self.config, self.segments)
        self.stop = threading.Event()

    def indicator(self, on: bool) -> None:
        color = RECORDING_COLOR if on else "NONE"
        self.kitty.rc("set-tab-color", f"--match=window_id:{self.window_id}",
                      f"active_bg={color}", f"inactive_bg={color}")
        try:
            import indicator
            indicator.update(self.kitty.rc, self.window_id, call=on)
        except Exception as e:  # noqa: BLE001 (the frame is cosmetic)
            log(f"indicator failed: {e}")

    def launch_helper(self, helper: Path) -> subprocess.Popen:
        return subprocess.Popen([str(helper)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def run(self) -> int:
        if not voice_type.load_config()["api_key"]:
            notify("Call recorder", "No ASR API key: run kitty/setup-voice.sh")
            return 1
        try:
            helper_bin = build_helper()
        except SystemExit as e:
            notify("Call recorder", str(e))
            return 1
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda *_: self.stop.set())
        tracks = {i: Track(name, self) for i, name in TRACKS.items()}
        self.transcriber.thread.start()
        helper = self.launch_helper(helper_bin)
        self.indicator(True)
        # typed but not run: Enter opens the live transcript when wanted
        self.kitty.type_text(LIVE_COMMAND)
        notify("Call recorder", f"Recording: {self.dir.name}")
        started = time.monotonic()
        buffer = b""
        kitty_pid = os.getppid()  # launched with exec: the parent is kitty
        last_tick = 0.0
        exit_code = 0
        try:
            while not self.stop.is_set():
                if os.getppid() != kitty_pid:
                    log("kitty is gone, stopping")
                    break
                fds = [helper.stdout.fileno(), helper.stderr.fileno()]
                ready, _, _ = select.select(fds, [], [], 0.5)
                if helper.stderr.fileno() in ready:
                    for line in os.read(helper.stderr.fileno(), 4096).decode(
                            errors="replace").splitlines():
                        if line.strip():
                            log(f"helper: {line.strip()}")
                if helper.stdout.fileno() in ready:
                    data = os.read(helper.stdout.fileno(), 65536)
                    if data:
                        buffer += data
                        while len(buffer) >= 5:
                            length = struct.unpack("<I", buffer[1:5])[0]
                            if len(buffer) < 5 + length:
                                break
                            track = tracks.get(buffer[0])
                            pcm, buffer = buffer[5:5 + length], buffer[5 + length:]
                            if track:
                                track.pad_to(time.monotonic() - started - len(pcm) / 2 / RATE)
                                track.feed(pcm)
                if helper.poll() is not None:
                    rest = helper.stderr.read().decode(errors="replace").strip()
                    if rest:
                        log(f"helper: {rest}")
                    if helper.returncode == 2:
                        notify("Call recorder", "Allow kitty in System Settings > Privacy & "
                                                "Security > Screen & System Audio Recording, "
                                                "then restart kitty")
                        exit_code = 1
                        break
                    log(f"helper exited ({helper.returncode}), relaunching")
                    time.sleep(1)
                    buffer = b""
                    helper = self.launch_helper(helper_bin)
                now = time.monotonic()
                if now - last_tick > 1:
                    last_tick = now
                    for track in tracks.values():  # silence while nothing arrives
                        track.pad_to(now - started - 1.0)
                    self.transcriber.retry_pending()
        finally:
            if helper.poll() is None:
                helper.terminate()
                try:
                    helper.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    helper.kill()
            for track in tracks.values():
                track.segmenter.flush()
                track.wav.close()
            self.indicator(False)
            # the audio is safe on disk: a new recording may start while the
            # last pieces are still being transcribed
            if running_pid() == os.getpid():
                PID_FILE.unlink(missing_ok=True)
            self.finish()
        return exit_code

    def finish(self) -> None:
        """Lets the queued pieces go through (bounded), then reports."""
        self.transcriber.queue.put(None)
        self.transcriber.thread.join(timeout=120)
        pending = len(self.segments.pending())
        self.segments.save()  # transcript.md with the final state
        transcript = self.dir / "transcript.md"
        if pending:
            notify("Call recorder", f"Saved with {pending} piece(s) pending; "
                                    f"run call_record.py retry. {transcript}")
        else:
            notify("Call recorder", f"Transcript ready: {transcript}")
        log(f"stopped: {self.dir}")


# ------------------------------------------------------------------ retry

def sessions_with_pending(config: dict) -> list[Path]:
    root = config["output_dir"]
    found = []
    for file in sorted(root.glob("*/segments.json")) if root.exists() else []:
        if any(i["status"] == "pending" for i in json.loads(file.read_text())):
            found.append(file.parent)
    return found


def retry(dirs: list[Path]) -> int:
    config = load_config()
    targets = dirs or sessions_with_pending(config)
    if not targets:
        print("nothing pending")
        return 0
    failed = 0
    for directory in targets:
        if PID_FILE.exists() and running_pid() and directory == current_session_dir():
            print(f"{directory}: still recording, skipped")
            continue
        for wav in directory.glob("*.wav"):
            fix_wav(wav)
        segments = Segments(directory)
        pending = segments.pending()
        print(f"{directory}: {len(pending)} pending")
        transcriber = Transcriber(config, segments)
        transcriber.offline = True  # no "unreachable" notification from the terminal
        for item in pending:
            if not transcriber.transcribe(item):
                print(f"  {item['file']}: {item.get('error')}")
                failed += 1
                break  # still offline: keep the rest for later
        segments.save()
        print(f"  transcript: {directory / 'transcript.md'}")
    return 1 if failed else 0


def latest_session(config: dict) -> Path | None:
    root = config["output_dir"]
    dirs = sorted(d for d in root.glob("*/") if (d / "segments.json").exists()) \
        if root.exists() else []
    return dirs[-1] if dirs else None


def live(directory: Path | None) -> int:
    """Prints each piece once transcribed, with its speaker and time. Follows
    the recording in progress (or the latest one) and ends a few seconds after
    the recording stops and nothing changes any more. (transcript.md is
    replaced on every update, so `tail -f` does not follow it.)"""
    config = load_config()
    directory = directory or current_session_dir() or latest_session(config)
    if not directory:
        print("no recording found")
        return 1
    print(f"{directory}  (ctrl+c to leave; the recording goes on)\n")
    shown: set[str] = set()
    speaker = None
    quiet_since = time.monotonic()
    warned_pending = 0
    try:
        while True:
            try:
                items = json.loads((directory / "segments.json").read_text())
            except (OSError, ValueError):
                items = []
            language = voice_type.load_config().get("language") or "es"
            labels = LABELS.get(language[:2], LABELS["en"])
            new = [i for i in sorted(items, key=lambda i: i["start"])
                   if i["status"] == "done" and i["file"] not in shown]
            for item in new:
                shown.add(item["file"])
                if not item.get("text"):
                    continue
                label = labels[item["track"]]
                if label != speaker:
                    color = "36" if item["track"] == "me" else "33"
                    print(f"\n\x1b[1;{color}m{label}\x1b[0m \x1b[2m[{clock(item['start'])}]\x1b[0m")
                    speaker = label
                print(item["text"], flush=True)
            pending = sum(1 for i in items if i["status"] == "pending" and i.get("error"))
            if pending > warned_pending:
                print(f"\x1b[2m({pending} piece(s) waiting for the ASR)\x1b[0m", flush=True)
            warned_pending = pending
            recording = running_pid() is not None and current_session_dir() == directory
            if new or recording:
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since > 10:
                print(f"\n\x1b[2mrecording finished: {directory / 'transcript.md'}\x1b[0m")
                return 0
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


def status() -> int:
    config = load_config()
    pid = running_pid()
    print(f"recording: {current_session_dir() if pid else 'no'}")
    for directory in sessions_with_pending(config):
        print(f"pending: {directory}")
    return 0


# ------------------------------------------------------------------ entry

def running_pid() -> int | None:
    try:
        pid = int(PID_FILE.read_text().split()[0])
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError, IndexError):
        return None


def current_session_dir() -> Path | None:
    try:
        return Path(PID_FILE.read_text().split(maxsplit=1)[1])
    except (OSError, IndexError):
        return None


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "retry":
        return retry([Path(a).expanduser() for a in sys.argv[2:]])
    if command == "status":
        return status()
    if command == "live":
        return live(Path(sys.argv[2]).expanduser() if len(sys.argv) > 2 else None)
    if command not in ("toggle", "stop"):
        print(__doc__)
        return 2
    pid = running_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        return 0
    if command == "stop":
        return 0
    if len(sys.argv) < 3:
        print("usage: call_record.py toggle <kitty-window-id>", file=sys.stderr)
        return 2
    session = Session(sys.argv[2])
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(f"{os.getpid()} {session.dir}")
    try:
        return session.run()
    finally:
        if running_pid() == os.getpid():
            PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
