"""Colored frame around a kitty window while dictation or the reader runs.

kitty only draws window borders when more than one window is visible, so with
a single window (and the tab bar hidden) the tab colors cannot be seen. This
module paints a frame instead: a transparent PNG with colored edges, set as
the window logo and stretched to the whole window (kitty.conf sets
`window_logo_scale 100 100`). Red = dictation, yellow = reader, purple = call
recorder; when several run, one ring each, in that order from the outside.

Shared by voice_type.py, screen_reader.py and call_record.py; standard
library only.
"""
from __future__ import annotations

import os
import struct
import zlib
from pathlib import Path
from typing import Callable

CACHE = Path.home() / ".cache" / "kitty-indicator"
DICTATION_PID = Path.home() / ".cache" / "kitty-voice" / "pid"
READER_PID = Path.home() / ".cache" / "kitty-reader" / "pid"
CALL_PID = Path.home() / ".cache" / "kitty-call" / "pid"
RED = (0xBF, 0x61, 0x6A)     # nord red, as the dictation tab color
YELLOW = (0xEB, 0xCB, 0x8B)  # nord yellow, as the reader tab color
PURPLE = (0xB4, 0x8E, 0xAD)  # nord purple, as the call recorder tab color
# Stretched to the window: 2 px of 800x500 is ~4 pt on a typical window.
WIDTH, HEIGHT, LINE = 800, 500, 2


def _png(path: Path, rings: list[tuple[int, int, int]]) -> Path:
    """Writes a WIDTHxHEIGHT RGBA PNG: transparent, with one LINE px ring per
    color, the first one outermost."""
    depth = LINE * len(rings)
    rows = []
    for y in range(HEIGHT):
        row = bytearray(b"\x00")  # filter type: none
        for x in range(WIDTH):
            d = min(x, y, WIDTH - 1 - x, HEIGHT - 1 - y)
            if d < depth:
                row += bytes(rings[d // LINE]) + b"\xff"
            else:
                row += b"\x00\x00\x00\x00"
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
           + chunk(b"IEND", b""))
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(png)
    tmp.replace(path)
    return path


def frame(dictation: bool, reader: bool, call: bool = False) -> Path | None:
    states = (("dictation", RED, dictation), ("reader", YELLOW, reader), ("call", PURPLE, call))
    rings = [color for _, color, on in states if on]
    if not rings:
        return None
    name = "-".join(n for n, _, on in states if on)
    path = CACHE / f"frame-{name}-v1.png"
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        _png(path, rings)
    return path


def _alive(pid_file: Path) -> bool:
    try:
        os.kill(int(pid_file.read_text().split()[0]), 0)  # call pid file: "<pid> <dir>"
        return True
    except (OSError, ValueError, IndexError):
        return False


def update(rc: Callable[..., object], window_id: str, *, dictation: bool | None = None,
           reader: bool | None = None, call: bool | None = None) -> None:
    """Sets the frame of a window from the state of both plugins. A plugin
    passes its own state explicitly (its pid file may still exist while it
    stops); the other one is read from its pid file. `rc` runs `kitten @`."""
    dictation = _alive(DICTATION_PID) if dictation is None else dictation
    reader = _alive(READER_PID) if reader is None else reader
    call = _alive(CALL_PID) if call is None else call
    image = frame(dictation, reader, call)
    rc("set-window-logo", f"--match=id:{window_id}", "--position=center", "--alpha=1",
       str(image) if image else "none")
