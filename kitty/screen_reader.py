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
the dictation plugin (voice_type.py) can ignore what the microphone hears. SIGUSR2 (sent by voice_language.py) reloads the language. When
the user starts talking, the dictation plugin sends SIGUSR1: the reader cuts the
audio, drops the queue and skips the rest of the answers in progress (blocks
under the same user message); the answer to the next question is read again.

Configuration (all optional) in ~/.config/kitty-reader.json:
  language   pocket-tts language (default "spanish")
  voice      pocket-tts voice (default: the tts skill default for the language)
  scope      "visible" (default) or "all" tmux panes
  poll       seconds between screen polls (default 0.6)
  speed      playback speed, pitch preserved with sox tempo (default 1.5; 1 = off)
  code_colors  SGR foreground of inline code spans (default ["38;5;153"]);
             paths, shortcuts and code in that color are read in a natural way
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
DEFAULTS = {"language": "spanish", "voice": None, "scope": "visible", "poll": 0.6, "speed": 1.5,
            # inline code color: 256-color inside tmux, truecolor in a bare kitty window
            "code_colors": ["38;5;153", "38;2;177;185;249"]}
READING_COLOR = "#ebcb8b"

os.environ["PATH"] = os.pathsep.join(
    [os.environ.get("PATH", ""), "/opt/homebrew/bin", "/usr/local/bin",
     "/Applications/kitty.app/Contents/MacOS"])

MARKERS = ("⏺", "●")
# Claude Code prints each sent user message on a line starting with one of these.
PROMPTS = ("❯", ">")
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

def extract_blocks(lines: list[str]) -> list[tuple[str, bool, str | None]]:
    """Prose blocks as (text, complete, anchor). A block is complete once
    something follows it (another marker, the input box, a prompt line), so a
    block that is still being printed at the bottom is not read yet. The
    anchor is the user message the block answers (the last prompt line above
    it), used to skip the rest of an answer after an interruption."""
    blocks: list[tuple[str, bool, str | None]] = []
    current: list[str] | None = None
    anchor: str | None = None
    previous_line = ""

    def close(complete: bool) -> None:
        nonlocal current
        if current:
            text = "\n".join(current).strip()
            if text:
                blocks.append((text, complete, anchor))
        current = None

    for raw in lines:
        line = raw.rstrip()
        stripped = line.lstrip()
        if line.startswith(PROMPTS) and not set(previous_line.strip()) <= set("─━"):
            # a sent user message (the input box line sits right under a rule)
            close(True)
            anchor = line[1:].strip()
            previous_line = line
            continue
        if line.strip():
            previous_line = line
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


# Inline code: Claude Code drops the backticks and paints the span in its own
# color. mark_code wraps those spans in these two control characters.
CODE_START, CODE_END = "\x01", "\x02"
# kitty's get-text writes truecolor with colons (38:2:R:G:B), tmux with semicolons
SGR = re.compile(r"\x1b\[([0-9;:]*)m")
OTHER_ESCAPES = re.compile(r"\x1b(?:\[[0-9;:?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][A-Za-z0-9])")


def mark_code(line: str, code_colors: list[str]) -> str:
    """Strips the ANSI escapes of a captured line, wrapping the spans painted
    with one of `code_colors` (SGR foreground, e.g. "38;5;153") in CODE_START /
    CODE_END."""
    out, in_code, pos = [], False, 0
    for m in SGR.finditer(line):
        out.append(OTHER_ESCAPES.sub("", line[pos:m.start()]))
        pos = m.end()
        params = re.sub(r";+", ";", m.group(1).replace(":", ";"))  # 38:2::R:G:B too
        if any(params == c or params.endswith(";" + c) or params.startswith(c + ";")
               for c in code_colors):
            now = True
        elif params in ("", "0", "39") or re.match(r"^(3[0-7]|9[0-7]|38;)", params):
            now = False
        else:
            now = in_code  # bold, background...: keeps the current state
        if now != in_code:
            out.append(CODE_START if now else CODE_END)
            in_code = now
    out.append(OTHER_ESCAPES.sub("", line[pos:]))
    if in_code:
        out.append(CODE_END)
    return "".join(out)


# Spoken phrases per language family (the reader language, set by Speaker).
# These are the words said aloud, so they are in each target language.
LANGUAGE = "spanish"
LETTER_NAMES = {"spanish": dict(zip(
    "abcdefghijklmnopqrstuvwxyz",
    "a be ce de e efe ge hache i jota ka ele eme ene o pe cu erre ese te u uve "
    "uve-doble equis i-griega zeta".split()))}
KEY_WORDS = {
    "spanish": {
        "ctrl": "control", "control": "control", "cmd": "comando", "command": "comando",
        "super": "comando", "opt": "opción", "option": "opción", "alt": "opción",
        "shift": "shift", "fn": "efe ene", "enter": "enter", "return": "enter",
        "esc": "escape", "escape": "escape", "space": "espacio", "tab": "tab",
        "backspace": "borrar", "delete": "suprimir", "up": "flecha arriba",
        "down": "flecha abajo", "left": "flecha izquierda", "right": "flecha derecha",
        ",": "coma", ".": "punto", "/": "barra", ";": "punto y coma", "-": "menos",
        "=": "igual", "[": "corchete", "]": "corchete", "`": "acento grave",
    },
    "english": {
        "ctrl": "control", "control": "control", "cmd": "command", "command": "command",
        "super": "command", "opt": "option", "option": "option", "alt": "option",
        "shift": "shift", "fn": "function", "enter": "enter", "return": "return",
        "esc": "escape", "escape": "escape", "space": "space", "tab": "tab",
        "backspace": "backspace", "delete": "delete", "up": "up arrow",
        "down": "down arrow", "left": "left arrow", "right": "right arrow",
        ",": "comma", ".": "period", "/": "slash", ";": "semicolon", "-": "minus",
        "=": "equals", "[": "bracket", "]": "bracket", "`": "backtick",
    },
    "french": {
        "ctrl": "contrôle", "control": "contrôle", "cmd": "commande", "command": "commande",
        "super": "commande", "opt": "option", "option": "option", "alt": "option",
        "shift": "majuscule", "fn": "fonction", "enter": "entrée", "return": "entrée",
        "esc": "échap", "escape": "échap", "space": "espace", "tab": "tabulation",
        "backspace": "retour arrière", "delete": "supprimer", "up": "flèche haut",
        "down": "flèche bas", "left": "flèche gauche", "right": "flèche droite",
        ",": "virgule", ".": "point", "/": "barre oblique", ";": "point-virgule",
        "-": "moins", "=": "égal", "[": "crochet", "]": "crochet", "`": "accent grave",
    },
}
# (file in a folder, a folder, the home folder)
PATH_PHRASES = {
    "spanish": ("{name}, de la carpeta {folder}", "la carpeta {folder}", "la carpeta de inicio"),
    "english": ("{name}, in the {folder} folder", "the {folder} folder", "the home folder"),
    "french": ("{name}, dans le dossier {folder}", "le dossier {folder}", "le dossier personnel"),
}


def phrases(table: dict):
    """The entry of a per-language table for the current language (English
    when the language has none)."""
    return table.get(LANGUAGE, table["english"]) if "english" in table else table.get(LANGUAGE, {})


SHORTCUT = re.compile(r"^(?:(?:ctrl|control|cmd|command|opt|option|alt|shift|super|fn)\+)+\S+$",
                      re.IGNORECASE)
PLAIN_PATH = re.compile(r"(?<![\w/])(?:~|\.{1,2})?/[\w.@+-]+(?:/[\w.@+-]+)*/?")
FILE_EXT = re.compile(r"\.[A-Za-z0-9]{1,6}$")


def words_of(name: str) -> str:
    """kitty-voice_javi.sops -> kitty voice javi sops"""
    return " ".join(w for w in re.split(r"[-_.\s]+", name) if w)


def humanize_path(path: str) -> str:
    """~/me/x/.manager/memory/despliegue-prod-nodos.md ->
    despliegue prod nodos, de la carpeta memory"""
    is_dir = path.endswith("/")
    # "...", "…" or "~" are not names: keep only the parts with letters or digits
    parts = [p for p in path.strip("/").split("/") if re.search(r"\w", p)]
    in_folder, folder, home = phrases(PATH_PHRASES)
    if not parts:
        return home if path.startswith("~") else ""
    last = parts[-1]
    if is_dir or not FILE_EXT.search(last):
        return folder.format(folder=words_of(last))
    name = words_of(FILE_EXT.sub("", last)) or words_of(last)
    if len(parts) > 1:
        return in_folder.format(name=name, folder=words_of(parts[-2]))
    return name


def humanize_shortcut(combo: str) -> str:
    keys = combo.split("+")
    key_words, letters = phrases(KEY_WORDS), LETTER_NAMES.get(LANGUAGE, {})
    spoken = []
    for k in keys:
        low = k.lower()
        if low in key_words:
            spoken.append(key_words[low])
        elif len(k) == 1 and low in letters:
            spoken.append(letters[low])
        elif len(k) == 1:
            spoken.append(k.upper())  # "M": the voice says the letter name
        else:
            spoken.append(words_of(k))
    return " ".join(spoken)


def humanize_code(span: str) -> str:
    """How an inline code span is read aloud ("" = skipped)."""
    s = span.strip()
    if not s:
        return ""
    if SHORTCUT.match(s):
        return humanize_shortcut(s)
    if re.fullmatch(r"[0-9a-f]{7,40}(?:…|\.\.\.)?", s):  # commit or sha prefix
        return ""
    if re.fullmatch(r"[\d.,]+", s):  # a number such as 1.3
        return s
    if re.match(r"^[a-z]+://", s):  # URL: just the host
        host = re.sub(r"^[a-z]+://", "", s).split("/")[0]
        return words_of(host)
    if " " not in s and ("/" in s or s.startswith("~")):
        return humanize_path(s)
    if " " not in s and FILE_EXT.search(s) and not s.startswith("."):
        return words_of(FILE_EXT.sub("", s))  # voice_type.py -> voice type
    if re.search(r"[{}\[\]=$|<>\"'\\]", s) or len(s.split()) > 3:
        return ""  # commands, JSON, expressions: not worth reading
    return words_of(s)


# ------------------------------------------------------------------ numbers (Spanish)

_UNITS = ("cero uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece "
          "catorce quince dieciséis diecisiete dieciocho diecinueve veinte veintiuno "
          "veintidós veintitrés veinticuatro veinticinco veintiséis veintisiete "
          "veintiocho veintinueve").split()
_TENS = {3: "treinta", 4: "cuarenta", 5: "cincuenta", 6: "sesenta", 7: "setenta",
         8: "ochenta", 9: "noventa"}
_HUNDREDS = {1: "ciento", 2: "doscientos", 3: "trescientos", 4: "cuatrocientos",
             5: "quinientos", 6: "seiscientos", 7: "setecientos", 8: "ochocientos",
             9: "novecientos"}
_MONTHS = ("enero febrero marzo abril mayo junio julio agosto septiembre octubre "
           "noviembre diciembre").split()
# unit -> (singular, plural)
_NUMBER_UNITS = {
    "ms": ("milisegundo", "milisegundos"), "s": ("segundo", "segundos"),
    "min": ("minuto", "minutos"), "h": ("hora", "horas"),
    "KB": ("kilobyte", "kilobytes"), "MB": ("mega", "megas"), "GB": ("giga", "gigas"),
    "TB": ("tera", "teras"), "MiB": ("mega", "megas"), "GiB": ("giga", "gigas"),
    "W": ("vatio", "vatios"), "kHz": ("kilohercio", "kilohercios"),
    "Hz": ("hercio", "hercios"), "€": ("euro", "euros"), "$": ("dólar", "dólares"),
}


def _below_thousand(n: int) -> str:
    if n < 30:
        return _UNITS[n]
    if n < 100:
        tens, unit = divmod(n, 10)
        return _TENS[tens] + (f" y {_UNITS[unit]}" if unit else "")
    if n == 100:
        return "cien"
    hundreds, rest = divmod(n, 100)
    return _HUNDREDS[hundreds] + (f" {_below_thousand(rest)}" if rest else "")


def _apocope(words: str) -> str:
    """uno -> un before "mil", "millones" or a noun ("veintiuno" -> "veintiún")."""
    if words.endswith("veintiuno"):
        return words[:-len("veintiuno")] + "veintiún"
    if words.endswith("uno"):
        return words[:-1]
    return words


def number_words(n: int) -> str:
    """Spanish cardinal: 1552 -> mil quinientos cincuenta y dos."""
    if n < 1000:
        return _below_thousand(n)
    if n < 1_000_000:
        thousands, rest = divmod(n, 1000)
        head = "mil" if thousands == 1 else f"{_apocope(_below_thousand(thousands))} mil"
        return head + (f" {_below_thousand(rest)}" if rest else "")
    if n < 1_000_000_000_000:
        millions, rest = divmod(n, 1_000_000)
        head = "un millón" if millions == 1 else f"{_apocope(number_words(millions))} millones"
        return head + (f" {number_words(rest)}" if rest else "")
    return " ".join(_UNITS[int(d)] for d in str(n))


def _decimal_words(integer: str, decimals: str) -> str:
    """1,5 -> uno coma cinco; 1.30 -> uno coma tres; 0.05 -> cero coma cero cinco."""
    decimals = decimals.rstrip("0") or "0"
    if decimals.startswith("0") or len(decimals) > 2:
        tail = " ".join(_UNITS[int(d)] for d in decimals)
    else:
        tail = number_words(int(decimals))
    return f"{number_words(int(integer))} coma {tail}"


def _time_words(h: int, m: int) -> str:
    hour = number_words(h)
    if m == 0:
        return f"{hour} en punto"
    return f"{hour} y {number_words(m)}"


NUMBER = re.compile(
    r"(?<![\w.,])(?P<int>\d{1,3}(?:\.\d{3})+|\d+)(?:[.,](?P<dec>\d+))?"
    r"(?![\w]|[.,]\d)(?:\s?(?P<unit>ms|min|MiB|GiB|KB|MB|GB|TB|kHz|Hz|s|h|W|€|\$)(?![\w]))?")


def verbalize_numbers(text: str) -> str:
    """Writes the numbers of a Spanish sentence the way they are said."""
    # dates: 2026-11-30 -> 30 de noviembre de 2026
    text = re.sub(r"\b(\d{4})-(\d{2})-(\d{2})\b",
                  lambda m: f"{number_words(int(m.group(3)))} de {_MONTHS[int(m.group(2)) - 1]} "
                            f"de {number_words(int(m.group(1)))}" if 1 <= int(m.group(2)) <= 12
                  else m.group(0), text)
    # times: 18:15:03 -> dieciocho y quince
    text = re.sub(r"(?<![\w:])([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?(?![\w:])",
                  lambda m: _time_words(int(m.group(1)), int(m.group(2))), text)
    # versions: 2.1.332 -> dos punto uno punto trescientos treinta y dos
    text = re.sub(r"(?<![\w.])\d+(?:\.\d+){2,}(?![\w.]|\.\d)",
                  lambda m: " punto ".join(number_words(int(p)) for p in m.group(0).split(".")),
                  text)
    # multipliers: x1.30 -> por uno coma tres
    # multipliers with decimals only: x1.30 -> por 1.30 (x86 stays as it is)
    text = re.sub(r"(?<![\w])x(?=\d+[.,]\d)", "por ", text)
    text = re.sub(r"(\d)\s?%", r"\1 por ciento", text)

    def number(m: re.Match) -> str:
        integer, dec, unit = m.group("int"), m.group("dec"), m.group("unit")
        if "." in integer:  # 1.552: thousands separator
            value, words = int(integer.replace(".", "")), number_words(int(integer.replace(".", "")))
        elif dec is not None and not (len(dec) == 3 and integer != "0" and
                                      m.group(0)[len(integer)] == "."):
            value, words = None, _decimal_words(integer, dec)
        elif dec is not None:  # 2.051 with one group: also thousands
            value = int(integer + dec)
            words = number_words(value)
        else:
            value, words = int(integer), number_words(int(integer))
        if not unit:
            return words
        singular, plural = _NUMBER_UNITS[unit]
        if value == 1:
            return f"{_apocope(words)} {singular}"
        if value is not None:
            words = _apocope(words) if words.endswith("uno") else words
        return f"{words} {plural}"

    text = NUMBER.sub(number, text)
    # "veintiuno mil" -> "veintiún mil", "treinta y uno millones" -> "treinta y un millones"
    return re.sub(r"\b(veintiuno|uno)(?= (?:mil|millones)\b)",
                  lambda m: "veintiún" if m.group(1) == "veintiuno" else "un", text)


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
        line = re.sub(CODE_START + "([^" + CODE_END + "]*)" + CODE_END,
                      lambda m: humanize_code(m.group(1)), line)
        line = re.sub(r"`([^`]+)`", lambda m: humanize_code(m.group(1)), line)
        line = line.replace(CODE_START, "").replace(CODE_END, "")
        line = PLAIN_PATH.sub(lambda m: humanize_path(m.group(0)), line)
        line = re.sub(r"(\*\*|__)", "", line)  # bold marks
        line = re.sub(r"(?<!\w)\*([^*]+)\*(?!\w)", r"\1", line)  # *italic*
        line = re.sub(r"\(\s*\)", "", line)  # parentheses left empty by a dropped span
        if LANGUAGE == "spanish":  # number words are only written for Spanish
            line = verbalize_numbers(line)
        line = re.sub(r"\s+([,.;:])", r"\1", re.sub(r"\s{2,}", " ", line)).strip()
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

    def __init__(self, config: dict):
        self.scope = config["scope"]
        self.code_colors = list(config["code_colors"])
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
        if not data:
            log("kitten @ ls returned no windows")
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
            raw = self.rc("get-text", f"--match=id:{wid}", "--extent=screen", "--ansi")
            texts[f"kitty:{wid}"] = [mark_code(line, self.code_colors) for line in raw.splitlines()]
        if uses_tmux or self.scope == "all":
            for pane in self.tmux_panes():
                p = subprocess.run([self.tmux, "capture-pane", "-p", "-e", "-J", "-t", pane,
                                    "-S", "-300"], capture_output=True, text=True)
                texts[f"tmux:{pane}"] = [mark_code(line, self.code_colors)
                                         for line in p.stdout.splitlines()]
        return texts

    def indicator(self, window_id: str, on: bool) -> None:
        color = READING_COLOR if on else "NONE"
        self.rc("set-tab-color", f"--match=window_id:{window_id}",
                f"active_fg={color}", f"inactive_fg={color}")
        try:  # frame around the window: visible even with the tab bar hidden
            import indicator
            indicator.update(self.rc, window_id, reader=on)
        except Exception as e:  # noqa: BLE001 (the frame is cosmetic)
            log(f"indicator failed: {e}")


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
        global LANGUAGE
        LANGUAGE = self.tts.family(self.language)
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
                if gen == self.generation:
                    self.ready[idx] = out
                    self.cond.notify_all()
                elif out:
                    out.unlink(missing_ok=True)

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
                generation = self.generation
            if not wav:
                continue
            if generation != self.generation:  # interrupted in between
                wav.unlink(missing_ok=True)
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

    def interrupt(self) -> None:
        """Cut the audio and drop everything queued; keep running."""
        with self.cond:
            self.generation += 1
            self.ready.clear()
            self.play_id = self.next_id
            while True:
                try:
                    self.jobs.get_nowait()
                except queue.Empty:
                    break
            self.cond.notify_all()
        player = self.player
        if player and player.poll() is None:
            player.terminate()
        SPEAKING_FLAG.unlink(missing_ok=True)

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
    screens = Screens(config)
    screens.indicator(window_id, True)
    # SIGUSR1 = "the user started talking" (sent by the dictation plugin)
    interrupted = threading.Event()
    signal.signal(signal.SIGUSR1, lambda *_: interrupted.set())
    # SIGUSR2 = "the language changed" (sent by voice_language.py)
    reload = threading.Event()
    signal.signal(signal.SIGUSR2, lambda *_: reload.set())
    seen: set[str] = set()
    known_sources: set[str] = set()
    previous: dict[str, dict[str, str]] = {}
    last_anchor: dict[str, str | None] = {}
    muted_anchor: dict[str, str | None] = {}
    speaker = None
    try:
        speaker = Speaker(config)  # may take a while on a cold start
        kitty_pid = os.getppid()  # launched with exec: the parent is kitty
        while not stop.is_set():
            if os.getppid() != kitty_pid:  # kitty quit: stop reading
                log("kitty is gone, stopping")
                break
            if reload.is_set():
                reload.clear()
                speaker.stop()
                config = load_config()
                speaker = Speaker(config)  # new language: its own model and pool
                log(f"language reloaded: {speaker.language}")
            if interrupted.is_set():
                interrupted.clear()
                speaker.interrupt()
                # skip the rest of the answers in progress; the next question
                # brings a new anchor and its answer is read again
                muted_anchor = dict(last_anchor)
                log("interrupted by the user")
            for source, lines in screens.snapshot().items():
                blocks = extract_blocks(lines)
                if blocks:
                    last_anchor[source] = blocks[-1][2]
                if source not in known_sources:
                    # first look at this pane: what is already there is old
                    known_sources.add(source)
                    log(f"watching {source}: {len(lines)} lines, {len(blocks)} blocks")
                    seen.update(block_key(t) for t, _, _ in blocks)
                    continue
                current = {}
                for text, complete, anchor in blocks:
                    key = block_key(text)
                    current[key] = text
                    if source in muted_anchor and anchor == muted_anchor[source]:
                        seen.add(key)
                        continue
                    stable = key in previous.get(source, {})
                    if complete and stable and key not in seen:
                        seen.add(key)
                        log(f"reading {len(text)} chars from {source}")
                        speaker.say(text)
                previous[source] = current
            interrupted.wait(float(config["poll"]))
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
