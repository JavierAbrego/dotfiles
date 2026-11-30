"""kitty watcher: the headset call button toggles dictation (like ctrl+shift+m).

Loaded through the `watcher` option of kitty.conf. On macOS a Bluetooth
headset in hands-free mode (tested with a Jabra Evolve 75 SE) does not send
play/pause when its call button is pressed with no call: it sends the HFP
"redial" command, which bluetoothd handles itself and logs as
"Received redial event from device ...". There is no public API for it, so
this watcher follows the unified log (`log stream`, no admin rights needed)
and, on each redial event, launches voice_type.py for the active window
exactly as the keyboard mapping does. While dictation runs the microphone keeps
an HFP "virtual call" open and the button sends "hang up" instead, which then
stops the dictation.

on_load runs once, inside the kitty process. Everything happens on kitty's
main thread through a timer: it reads `log stream` without blocking and does
the launch (no Python threads, which kitty's C main loop starves).
"""
from __future__ import annotations

import os
import pty
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REDIAL_MARK = "Received redial event"
# While dictation has the microphone open, macOS keeps a "virtual call" with
# the headset, and the same button sends "hang up" (AT+CHUP) instead.
HANGUP_MARK = "Received call hangup event"
PREDICATE = ('process == "bluetoothd" AND category == "Server.Handsfree" '
             f'AND (eventMessage CONTAINS "{REDIAL_MARK}" '
             f'OR eventMessage CONTAINS "{HANGUP_MARK}")')
ANSI = re.compile(r"\x1b\[[0-9;]*m")
DICTATION_PID = Path.home() / ".cache" / "kitty-voice" / "pid"
DEBOUNCE_SECONDS = 1.5
DICTATION = ('PATH=/opt/homebrew/bin:/usr/local/bin:$PATH exec python3 '
             '"$HOME/dotfiles/kitty/voice_type.py" toggle "$1"')

_started = False
LOG_FILE = Path.home() / ".cache" / "kitty-voice" / "watcher.log"


def _log(msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def button_event(line: str) -> str | None:
    """"redial", "hangup" or None. `log stream` first prints a header that
    repeats the predicate (and so the marks): only a bluetoothd entry counts."""
    line = ANSI.sub("", line)  # in a pty `log` colors the process name
    if "bluetoothd[" not in line or line.startswith("Filtering"):
        return None
    if REDIAL_MARK in line:
        return "redial"
    if HANGUP_MARK in line:
        return "hangup"
    return None


def dictation_running() -> bool:
    try:
        os.kill(int(DICTATION_PID.read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


class LogFollower:
    """Keeps `log stream` running and reads it without blocking.

    No thread: kitty runs its main loop in C and Python threads barely get to
    run, so a thread blocked on the stream never saw the button lines. The
    kitty timer calls poll() on the main thread instead."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.master: int | None = None
        self.pending = b""
        self.retry_at = 0.0

    def start(self) -> None:
        # the shell kills `log stream` once kitty is gone, so a restart of
        # kitty never leaves an orphan behind
        guard = ('/usr/bin/log stream --color none --style compact --predicate "$1" & child=$!; '
                 'while kill -0 "$2" 2>/dev/null && kill -0 "$child" 2>/dev/null; '
                 'do sleep 2; done; kill "$child" 2>/dev/null')
        # a pseudo-terminal, not a pipe: on a pipe `log stream` buffers its
        # output for kilobytes and the button lines never arrive in time
        master, slave = pty.openpty()
        self.proc = subprocess.Popen(["/bin/sh", "-c", guard, "headset", PREDICATE,
                                      str(os.getpid())],
                                     stdout=slave, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL)
        os.close(slave)
        os.set_blocking(master, False)
        self.master, self.pending = master, b""
        _log(f"log stream started (pid {self.proc.pid})")

    def stop(self) -> None:
        if self.master is not None:
            os.close(self.master)
        self.master, self.proc = None, None

    def poll(self) -> list[str]:
        """Button events ("redial"/"hangup") seen since the last call."""
        now = time.monotonic()
        if self.proc is None:
            if now >= self.retry_at:
                try:
                    self.start()
                except OSError as e:
                    _log(f"log stream failed to start: {e}")
                    self.retry_at = now + 5
            return []
        chunks = []
        while True:
            try:
                data = os.read(self.master, 65536)
            except BlockingIOError:
                break
            except OSError:  # EIO: the child side is gone
                data = b""
            if not data:
                _log("log stream ended, restarting in 5 s")
                self.stop()
                self.retry_at = now + 5
                break
            chunks.append(data)
        self.pending += b"".join(chunks)
        *lines, self.pending = self.pending.split(b"\n")
        events = []
        for raw in lines:
            kind = button_event(raw.decode(errors="replace"))
            if kind:
                _log(f"button: {kind}")
                events.append(kind)
        return events


def on_load(boss: Any, data: dict[str, Any]) -> None:
    global _started
    if _started or sys.platform != "darwin":
        return
    _started = True
    from kitty.fast_data_types import add_timer

    follower = LogFollower()
    last = [0.0]

    def tick(_timer_id: Any = None) -> None:
        pressed = False
        for kind in follower.poll():
            # "hang up" only stops a running dictation: a real call (Teams...)
            # ending with the button must not start one
            if kind == "hangup" and not dictation_running():
                _log("hangup ignored: dictation is not running")
                continue
            now = time.monotonic()
            if now - last[0] >= DEBOUNCE_SECONDS:
                last[0] = now
                pressed = True
        if not pressed:
            return
        try:
            # the active window, or the last focused one when kitty is not the
            # frontmost app while the button is pressed
            window = boss.active_window
            if window is None:
                windows = list(boss.window_id_map.values())
                window = max(windows, key=lambda w: getattr(w, "last_focused_at", 0),
                             default=None)
            if window is None:
                _log("no kitty window to dictate into")
                return
            result = boss.call_remote_control(window, (
                "launch", "--type=background", "--allow-remote-control",
                "sh", "-c", DICTATION, "voice", str(window.id)))
            _log(f"toggled dictation in window {window.id}: {result!r}")
        except Exception as e:  # noqa: BLE001 (never break kitty's main loop)
            _log(f"launch failed: {type(e).__name__}: {e}")

    add_timer(tick, 0.2, True)
    _log(f"watcher loaded in kitty {os.getpid()}")
