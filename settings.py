"""Settings for Lawn Mower: which config.toml values the Settings tab shows, how they're
checked, and writing them back to config.toml without disturbing its comments or layout.

Copyright (c) 2026 GryphonHeart LLC. All rights reserved.
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

import shorts

# Each field: section, key, label, type, and optional help, min, max, step, unit, options, slider, more
# (more = tucked under "More settings"). The OBS password is a "secret": the Settings tab is never sent it,
# only whether one is saved, and an empty box leaves it unchanged.
SECTIONS = [
    {"id": "obs", "title": "OBS", "fields": [
        {"section": "obs", "key": "_status", "label": "Connection", "type": "obs_status"},
        {"section": "obs", "key": "url", "label": "OBS WebSocket address", "type": "text",
         "help": "ws://127.0.0.1:4455 when OBS runs on this PC. On another PC, use its address, like ws://192.168.1.20:4455."},
        {"section": "obs", "key": "password", "label": "OBS WebSocket password", "type": "secret",
         "help": "In OBS: Tools > WebSocket Server Settings > Show Connect Info. Kept in config.toml on this PC."},
    ]},
    {"id": "clipping", "title": "Clipping", "fields": [
        {"section": "clips", "key": "cooldown_seconds", "slider": True, "label": "Time between automatic clips", "type": "int",
         "min": 0, "max": 600, "unit": "s", "help": "Clip now and the Replay Buffer hotkey ignore this."},
        {"section": "clips", "key": "folder", "label": "Clip folder", "type": "folder",
         "help": "Empty means an Auto Clips folder next to OBS's recordings."},
        {"section": "clips", "key": "start_replay_buffer_with_stream", "label": "Start the Replay Buffer when you go live", "type": "bool"},
        {"section": "clips", "key": "stop_replay_buffer_with_stream", "label": "Stop it again when the stream ends", "type": "bool",
         "help": "Only if Lawn Mower was the one that started it."},
        {"section": "clips", "key": "open_review_after_stream", "label": "Show the Clips tab when a stream with clips ends", "type": "bool"},
        {"section": "clips", "key": "chat_lines_in_journal", "label": "Chat lines saved with each clip", "type": "int",
         "min": 0, "max": 50, "more": True},
        {"section": "log", "key": "status_minutes", "label": "History snapshot every", "type": "int", "min": 0, "max": 120,
         "unit": "min", "more": True, "help": "How often the History tab gets a data point while you're live. 0 turns it off."},
    ]},
    {"id": "mic", "title": "Mic", "preview": "mic", "fields": [
        {"section": "audio", "key": "enabled", "label": "Clip when you get loud", "type": "bool"},
        {"section": "audio", "key": "input", "label": "Mic source in OBS", "type": "input"},
        {"section": "audio", "key": "jump_db", "slider": True, "label": "How much louder than your normal talking", "type": "float",
         "min": 3, "max": 30, "step": 1, "unit": "dB", "help": "Lower clips more often. Every 6 dB is about twice as loud."},
        {"section": "audio", "key": "min_db", "slider": True, "label": "Never clip below", "type": "float", "min": -60, "max": 0, "step": 1,
         "unit": "dB", "help": "A floor, so a quiet stretch doesn't make ordinary talking count as loud."},
        {"section": "audio", "key": "save_delay_seconds", "label": "Wait before saving", "type": "int", "min": 0, "max": 30,
         "unit": "s", "help": "So your reaction after the moment is in the clip too."},
        {"section": "audio", "key": "silence_db", "label": "Quieter than this is silence", "type": "float", "min": -90,
         "max": -20, "step": 1, "unit": "dB", "more": True, "help": "Silent moments don't count toward your normal level."},
        {"section": "audio", "key": "baseline_seconds", "label": "Normal level is learned over", "type": "int", "min": 30,
         "max": 600, "unit": "s", "more": True},
    ]},
    {"id": "chat", "title": "Chat", "preview": "chat", "fields": [
        {"section": "chat", "key": "enabled", "label": "Clip when chat gets busy", "type": "bool"},
        {"section": "twitch", "key": "channel", "label": "Twitch channel", "type": "text"},
        {"section": "chat", "key": "min_users", "slider": True, "label": "Chatters needed", "type": "int", "min": 1, "max": 20,
         "help": "Different people chatting within the window."},
        {"section": "chat", "key": "min_score", "slider": True, "label": "Activity score needed", "type": "float", "min": 1, "max": 50,
         "step": 1, "help": "Each message counts 1, or 2 with a hype word like LUL or 💀."},
        {"section": "chat", "key": "multiplier", "slider": True, "label": "Times busier than normal", "type": "float", "min": 1, "max": 10,
         "step": 0.5, "unit": "×"},
        {"section": "chat", "key": "save_delay_seconds", "label": "Wait before saving", "type": "int", "min": 0, "max": 30, "unit": "s"},
        {"section": "chat", "key": "clip_command", "label": "Clip command", "type": "text", "help": "Leave empty to turn it off."},
        {"section": "chat", "key": "clip_command_who", "label": "Who can use it", "type": "choice",
         "options": [["everyone", "Everyone"], ["mods", "Mods and you"]]},
        {"section": "chat", "key": "hype_words", "label": "Hype words", "type": "list", "more": True,
         "help": "Comma separated. Messages with these count double."},
        {"section": "chat", "key": "ignore_users", "label": "Ignore these accounts", "type": "list", "more": True,
         "help": "Comma separated, for bots."},
        {"section": "chat", "key": "window_seconds", "label": "Window", "type": "int", "min": 3, "max": 60, "unit": "s", "more": True},
        {"section": "chat", "key": "baseline_seconds", "label": "Normal activity is learned over", "type": "int",
         "min": 60, "max": 1800, "unit": "s", "more": True},
        {"section": "chat", "key": "max_messages_per_user", "label": "Most messages counted per chatter", "type": "int",
         "min": 1, "max": 10, "more": True, "help": "Per window, so one person spamming can't set it off."},
        {"section": "chat", "key": "hype_bonus", "label": "Extra score for a hype word", "type": "float",
         "min": 0, "max": 5, "step": 0.5, "more": True},
    ]},
    {"id": "twitch", "title": "Twitch", "fields": [
        {"section": "twitch", "key": "_account", "label": "Twitch account", "type": "twitch_account",
         "help": "Lawn Mower signs in to mark your VODs and make clips. You approve it once on twitch.tv."},
        {"section": "twitch", "key": "markers", "label": "Mark the VOD at every clip", "type": "bool",
         "help": "Markers are private to you and show in Twitch's Highlighter. Needs Store past broadcasts on."},
        {"section": "twitch", "key": "clip_on_keep", "label": "Make a Twitch clip when you keep a clip", "type": "bool",
         "help": "Made from the VOD at the clip's marker, with the title you type. Twitch clips are public."},
        {"section": "twitch", "key": "clip_seconds", "label": "Twitch clip length", "type": "int", "min": 5, "max": 60,
         "unit": "s", "slider": True, "help": "The end of your clip, up to Twitch's 60-second limit."},
    ]},
    {"id": "shorts", "title": "Captions and verticals", "fields": [
        {"section": "shorts", "key": "enabled", "label": "Make captions and a vertical when you keep a clip", "type": "bool"},
        {"section": "shorts", "key": "burn_captions", "label": "Put captions on the vertical", "type": "bool"},
        {"section": "shorts", "key": "uppercase", "label": "Captions in capitals", "type": "bool"},
        {"section": "shorts", "key": "font", "label": "Font", "type": "text"},
        {"section": "shorts", "key": "font_size", "slider": True, "label": "Font size", "type": "int", "min": 30, "max": 160},
        {"section": "shorts", "key": "highlight_color", "label": "Color of the word being spoken", "type": "color"},
        {"section": "shorts", "key": "caption_height", "slider": True, "label": "Caption position", "type": "float", "min": 0, "max": 1,
         "step": 0.05, "help": "0 is the top of the video, 1 the bottom."},
        {"section": "shorts", "key": "max_words", "label": "Words per caption", "type": "int", "min": 1, "max": 8, "more": True},
        {"section": "shorts", "key": "max_chars", "label": "Letters per caption", "type": "int", "min": 6, "max": 40, "more": True},
        {"section": "shorts", "key": "captions_model", "label": "Speech model", "type": "choice", "more": True,
         "options": [["large-v3-turbo", "large-v3-turbo (fast, accurate)"], ["large-v3", "large-v3 (slowest, most accurate)"],
                     ["medium", "medium"], ["small", "small (fastest)"]]},
        {"section": "shorts", "key": "language", "label": "Language", "type": "text", "more": True,
         "help": "Empty detects it. Or a code like en."},
    ]},
]

FIELDS = {(f["section"], f["key"]): f for s in SECTIONS for f in s["fields"]}


def values(cfg: dict, for_ui: bool = False) -> dict:
    """Current values, keyed "section.key". for_ui blanks secrets (see secrets_saved)."""
    sh = shorts.settings(cfg)
    out = {}
    for (sec, key), f in FIELDS.items():
        v = sh.get(key) if sec == "shorts" else cfg.get(sec, {}).get(key)
        if for_ui and f["type"] == "secret":
            v = ""
        out[f"{sec}.{key}"] = v
    return out


def secrets_saved(cfg: dict) -> dict:
    """Which secrets have a value saved, keyed "section.key"."""
    return {f"{sec}.{key}": bool(cfg.get(sec, {}).get(key))
            for (sec, key), f in FIELDS.items() if f["type"] == "secret"}


def check_obs_url(v: str) -> str:
    v = v.strip()
    if not v:
        return "ws://127.0.0.1:4455"
    if "://" not in v:
        v = "ws://" + v
    if not re.fullmatch(r"wss?://[A-Za-z0-9.\-\[\]:]+(:\d{1,5})?/?", v):
        raise ValueError("OBS WebSocket address: use the form ws://127.0.0.1:4455.")
    return v.rstrip("/")


def clean(raw: dict) -> dict[tuple[str, str], object]:
    """Check and convert values from the Settings tab. Raises ValueError with a readable message."""
    out = {}
    for name, v in raw.items():
        sec, _, key = name.partition(".")
        f = FIELDS.get((sec, key))
        if not f or f["type"] in ("twitch_account", "obs_status"):
            continue  # not something the tab may change
        if f["type"] == "secret":
            if isinstance(v, dict) and v.get("clear"):
                out[(sec, key)] = ""  # "Forget"
            elif isinstance(v, str) and v != "":
                if "\n" in v or "\r" in v:
                    raise ValueError(f"{f['label']}: one line only.")
                out[(sec, key)] = v.strip()
            continue  # an empty box keeps the saved one
        t, label = f["type"], f["label"]
        if t == "bool":
            v = bool(v)
        elif t in ("int", "float"):
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{label}: enter a number.")
            if "min" in f and v < f["min"] or "max" in f and v > f["max"]:
                raise ValueError(f"{label}: use a number from {f['min']:g} to {f['max']:g}.")
            v = int(round(v)) if t == "int" else (int(v) if v.is_integer() else round(v, 3))
        elif t == "list":
            items = v if isinstance(v, list) else str(v).split(",")
            v = [str(x).strip() for x in items if str(x).strip()]
        elif t == "choice":
            if v not in [o[0] for o in f["options"]]:
                raise ValueError(f"{label}: pick one of the options.")
        elif t == "color":
            v = str(v).strip()
            if not re.fullmatch(r"#[0-9A-Fa-f]{6}", v):
                raise ValueError(f"{label}: use a color like #FFD43B.")
            v = v.upper()
        else:  # text, folder, input
            v = str(v).strip()
            if "\n" in v:
                raise ValueError(f"{label}: one line only.")
            if key == "channel":
                v = v.lower().lstrip("#")
            if (sec, key) == ("obs", "url"):
                v = check_obs_url(v)
            if t == "folder" and v and not Path(v).is_dir():
                raise ValueError(f"{label}: that folder doesn't exist.")
        out[(sec, key)] = v
    return out


# --------------------------------------------------------------------------- writing config.toml

def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return f"{v:g}" if isinstance(v, float) else str(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)  # a valid TOML basic string
    if isinstance(v, list):
        one_line = "[" + ", ".join(toml_value(x) for x in v) + "]"
        if len(one_line) <= 80:
            return one_line
        lines, cur = [], "  "
        for x in v:
            piece = toml_value(x) + ", "
            if len(cur) + len(piece) > 92:
                lines.append(cur.rstrip())
                cur = "  "
            cur += piece
        lines.append(cur.rstrip().rstrip(","))
        return "[\n" + "\n".join(lines) + "\n]"
    raise TypeError(type(v))


def _value_end(lines: list[str], i: int, start: int) -> tuple[int, str]:
    """Where a value that begins at lines[i][start:] ends: (last line index, trailing comment)."""
    depth, quote, j, col = 0, None, i, start
    while j < len(lines):
        line = lines[j]
        k = col
        while k < len(line):
            ch = line[k]
            if quote:
                if ch == "\\" and quote == '"':
                    k += 1
                elif ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
            elif ch == "#":
                if depth == 0:
                    return j, line[k:]
                break  # a comment inside a multi-line array: skip the rest of this line
            k += 1
        if depth <= 0:
            return j, ""
        j, col = j + 1, 0
    return len(lines) - 1, ""


def update_toml(text: str, changes: dict[tuple[str, str], object]) -> str:
    lines = text.splitlines()
    todo = dict(changes)
    section, last_in_section, i = None, {}, 0
    header = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(#.*)?$")
    keyline = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)")
    while i < len(lines):
        line = lines[i]
        if m := header.match(line):
            section = m.group(1)
            last_in_section[section] = i
            i += 1
            continue
        m = keyline.match(line)
        if m and section is not None:
            end, comment = _value_end(lines, i, m.end())
            key = m.group(2)
            if (section, key) in todo:
                new = f"{m.group(1)}{key} = {toml_value(todo.pop((section, key)))}"
                if comment and "\n" not in new:  # keep the comment, in its old column when it fits
                    col = len(lines[end]) - len(comment) if end == i else 0
                    new += " " * max(2, col - len(new)) + comment
                lines[i:end + 1] = new.split("\n")
                end = i + new.count("\n")
            last_in_section[section] = end
            i = end + 1
            continue
        i += 1
    # keys that weren't in the file: add them to their section, or a new section at the end
    for (section, key), v in sorted(todo.items(), key=lambda kv: kv[0]):
        new = f"{key} = {toml_value(v)}".split("\n")
        if section in last_in_section:
            at = last_in_section[section] + 1
            lines[at:at] = new
            for s, idx in last_in_section.items():
                if idx >= at:
                    last_in_section[s] = idx + len(new)
            last_in_section[section] = at + len(new) - 1
        else:
            lines += ["", f"[{section}]"] + new
            last_in_section[section] = len(lines) - 1
    return "\n".join(lines) + "\n"


def save(path: Path, cfg: dict, changes: dict[tuple[str, str], object]) -> list[str]:
    """Write changes to config.toml and into cfg (in place). Returns the names of changed settings."""
    current = values(cfg)
    changes = {k: v for k, v in changes.items() if current.get(f"{k[0]}.{k[1]}") != v}
    if not changes:
        return []
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    new_text = update_toml(text, changes)
    parsed = tomllib.loads(new_text)  # never write a file that doesn't read back the same
    for (sec, key), v in changes.items():
        if parsed.get(sec, {}).get(key) != v:
            raise ValueError(f"Could not write {sec}.{key} to config.toml safely; nothing was changed.")
    tmp = path.with_suffix(".toml.tmp")
    tmp.write_text(new_text, encoding="utf-8")
    os.replace(tmp, path)
    for (sec, key), v in changes.items():
        cfg.setdefault(sec, {})[key] = v
    return [FIELDS[k]["label"] for k in changes]
