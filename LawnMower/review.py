"""Clip review for Lawn Mower: the clip list, Keep / Delete decisions and the background
captions + vertical jobs. Lawn Mower's Clips tab is the front end for this.

Keep moves a clip into "Kept" (optionally renamed to a title you type); Delete sends it
to the Recycle Bin. Decisions are stored in review.json next to the clips.
"""
from __future__ import annotations

import ctypes
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import tomllib
import queue
import uuid
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

try:
    import shorts  # captions + vertical versions (needs ffmpeg; captions need faster-whisper)
except Exception:  # pragma: no cover
    shorts = None

HERE = Path(__file__).resolve().parent
VIDEO_EXT = {".mp4", ".mkv", ".mov", ".webm", ".flv"}
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/x-matroska", ".mkv")


# --------------------------------------------------------------------------- setup

def load_config() -> dict:
    p = HERE / "config.toml"
    if not p.exists():
        return {}
    with p.open("rb") as f:
        return tomllib.load(f)


def find_clip_folder(cfg: dict) -> Path | None:
    """None until known: set [clips] folder in config.toml, or the clipper records it with the first clip."""
    folder = cfg.get("clips", {}).get("folder", "")
    if folder:
        return Path(folder)
    state = HERE / "clip_folder.txt"  # written by autoclipper.py when it files a clip
    if state.exists():
        return Path(state.read_text(encoding="utf-8").strip())
    return None


def moment_from_end(reasons: list, cfg: dict) -> float | None:
    """Roughly how many seconds before the end of the clip the moment happened."""
    if not reasons:
        return None
    chat_delay = cfg.get("chat", {}).get("save_delay_seconds", 2)
    mic_delay = cfg.get("audio", {}).get("save_delay_seconds", 8)
    kind = reasons[0].get("kind")
    if kind in ("chat", "command"):
        return chat_delay + 10   # chat reacts ~5-15 s after the moment
    if kind == "mic":
        return mic_delay + 1
    if kind == "manual":
        return 10
    return None


def safe_filename(s: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s).strip().rstrip(".")[:120]


def unique_path(p: Path, allow: Path | None = None) -> Path:
    if not p.exists() or p == allow:
        return p
    n = 2
    while True:
        q = p.with_name(f"{p.stem} ({n}){p.suffix}")
        if not q.exists() or q == allow:
            return q
        n += 1


def move_with_retry(src: Path, dest: Path) -> None:
    for attempt in range(15):  # the browser may still be reading the file
        try:
            shutil.move(src, dest)
            return
        except PermissionError:
            if attempt == 14:
                raise
            time.sleep(0.3)


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def send_to_recycle_bin(path: Path) -> None:
    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(hwnd=None, wFunc=FO_DELETE, pFrom=str(path.resolve()) + "\0\0", pTo=None,
                         fFlags=FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI)
    for attempt in range(15):
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc == 0 and not path.exists():
            return
        time.sleep(0.3)
    raise OSError(f"Could not move {path.name} to the Recycle Bin (code {rc}); is it open somewhere?")


# --------------------------------------------------------------------------- clip store

ROLE_NAMES = {  # file name for each of a clip's files, from its title/stem
    "main": "{stem}{ext}",
    "srt": "{stem}.srt",
    "vertical": "{stem} - vertical.mp4",
    "vertical_raw": "{stem} - vertical (no captions){ext}",
}
GENERATED = ("vertical", "srt")
# Trim state that follows a clip between review and Kept: "trim" is a cut not made yet
# ({start, end, full} seconds); "cut_end" and "length" record cuts already made, for the Twitch clip.
CARRIED = ("trim", "cut_end", "length", "captions", "caption_style")
# Captions are made when a clip is opened in review, so they can be checked and edited before Keep.
# r["captions"] = {state, words: [[start, end, text], ...] in seconds of the clip's current main file,
#   full: that file's length, gen: r["length"] when made (changes when a trim is cut), edited, v: revision}
# r["caption_style"] = per-clip changes to the caption settings (position, size, ...).
STYLE_KEYS = {"caption_height": (float, 0.05, 0.95), "font_size": (int, 30, 200), "max_words": (int, 1, 8),
              "uppercase": (bool, None, None), "highlight_color": (str, None, None)}


class Store:
    """Clip list from clips.jsonl, plus review decisions and file locations in review.json."""

    def __init__(self, folder: Path, cfg: dict, twitch=None):
        self.folder, self.cfg, self.twitch = folder, cfg, twitch
        self.shorts = shorts.settings(cfg) if shorts else {"enabled": False}
        self.lock = threading.RLock()
        self.review_file = folder / "review.json"
        self.jobs: queue.Queue[str] = queue.Queue()
        self.busy = False  # a job is running; the server waits for it before quitting
        self.twitch_jobs: queue.Queue[str] = queue.Queue()
        self.twitch_busy = False
        self.caption_jobs: queue.Queue[str] = queue.Queue()

    # ---- storage

    def _review(self) -> dict:
        try:
            return json.loads(self.review_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_review(self, r: dict) -> None:
        tmp = self.review_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(r, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.review_file)

    def _journal(self) -> dict[str, dict]:
        out = {}
        try:
            with (self.folder / "clips.jsonl").open(encoding="utf-8") as f:
                for line in f:
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if e.get("file") and e["file"] not in out:
                        out[e["file"]] = e
        except FileNotFoundError:
            pass
        return out

    def _files(self, clip_id: str, entry: dict | None, r: dict) -> dict[str, str]:
        """Where each of a clip's files is now (relative to the clip folder)."""
        files = {"main": clip_id}
        if entry and entry.get("vertical"):
            files["vertical_raw"] = entry["vertical"]
        if "path" in r:  # older review.json entries
            files["main"] = r["path"]
        files.update(r.get("files", {}))
        return files

    def _abs(self, rel: str) -> Path:
        p = (self.folder / rel).resolve()
        if self.folder.resolve() not in p.parents:
            raise PermissionError("outside the clip folder")
        return p

    # ---- listing

    def clips(self) -> list[dict]:
        with self.lock:
            rev, journal = self._review(), self._journal()
            entries = dict(journal)
            verticals = {e["vertical"] for e in journal.values() if e.get("vertical")}
            if self.folder.exists():  # clips with no log entry (e.g. saved before the clipper ran)
                for p in self.folder.iterdir():
                    if (p.is_file() and p.suffix.lower() in VIDEO_EXT and p.name not in entries
                            and p.name not in verticals and not p.stem.endswith("(vertical)")):
                        entries[p.name] = {"file": p.name, "reasons": [], "chat": [],
                                           "time": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
            out = []
            for clip_id, e in entries.items():
                r = rev.get(clip_id, {})
                status = r.get("status", "new")
                files = {role: rel for role, rel in self._files(clip_id, e, r).items() if (self.folder / rel).exists()}
                if status != "deleted" and "main" not in files:
                    status = "missing"
                out.append({
                    "id": clip_id, "time": e.get("time", ""), "stream_time": e.get("stream_time"),
                    "reasons": e.get("reasons", []), "chat": e.get("chat", []),
                    "status": status, "title": r.get("title", ""), "files": files,
                    "job": r.get("job"), "moment_from_end": moment_from_end(e.get("reasons", []), self.cfg),
                    "marker": e.get("twitch"), "twitch": r.get("twitch"),
                    "trim": r.get("trim"), "trimmed": r.get("length"),
                    "captions": self._caption_summary(r),
                })
            out.sort(key=lambda c: c["time"], reverse=True)
            return out

    def current_path(self, clip_id: str, role: str = "main") -> Path:
        with self.lock:
            rel = self._files(clip_id, self._journal().get(clip_id), self._review().get(clip_id, {})).get(role)
            if not rel:
                raise FileNotFoundError(role)
            return self._abs(rel)

    # ---- decisions

    def _place(self, clip_id: str, r: dict, files: dict, stem: str, folder: Path) -> dict:
        """Move every file of a clip into `folder` under names built from `stem`."""
        moved = {}
        main = self._abs(files["main"])
        stem = unique_path(folder / ROLE_NAMES["main"].format(stem=stem, ext=main.suffix), allow=main).stem
        for role, rel in files.items():
            cur = self._abs(rel)
            if not cur.exists():
                continue
            dest = folder / ROLE_NAMES[role].format(stem=stem, ext=cur.suffix)
            if cur != dest:
                dest = unique_path(dest, allow=cur)
                move_with_retry(cur, dest)
            moved[role] = dest.relative_to(self.folder).as_posix()
        return moved

    def keep(self, clip_id: str, title: str) -> None:
        with self.lock:
            rev, entry = self._review(), self._journal().get(clip_id)
            r = rev.get(clip_id, {})
            files = self._files(clip_id, entry, r)
            kept = self.folder / "Kept"
            kept.mkdir(exist_ok=True)
            r = {"status": "kept", "title": title, "job": r.get("job"), "twitch": r.get("twitch"),
                 **{k: r[k] for k in CARRIED if k in r},
                 "files": self._place(clip_id, r, files, safe_filename(title) or Path(clip_id).stem, kept)}
            if self._twitch_ready(entry) and not (r["twitch"] and r["twitch"].get("state") in ("queued", "working", "done")):
                r["twitch"] = {"state": "queued"}
                self.twitch_jobs.put(clip_id)
            job_state = (r["job"] or {}).get("state")
            if (r.get("trim") and job_state not in ("queued", "working")) or \
                    (self.shorts.get("enabled") and job_state not in ("queued", "working", "done")):
                r["job"] = {"state": "queued"}
                self.jobs.put(clip_id)
            rev[clip_id] = r
            self._save_review(rev)

    def process(self, clip_id: str) -> None:
        """Make captions and the vertical again (e.g. after an error)."""
        with self.lock:
            rev = self._review()
            r = rev.get(clip_id, {})
            if r.get("status") != "kept":
                raise ValueError("Keep the clip first.")
            r["job"] = {"state": "queued"}
            self._save_review(rev)
            self.jobs.put(clip_id)

    def unkeep(self, clip_id: str) -> None:
        with self.lock:
            rev, entry = self._review(), self._journal().get(clip_id)
            files = self._files(clip_id, entry, rev.get(clip_id, {}))
            for role in GENERATED:  # made from the clip; recoverable from the Recycle Bin
                if role in files and self._abs(files[role]).exists():
                    send_to_recycle_bin(self._abs(files[role]))
            back = {}
            for role, original in (("main", clip_id), ("vertical_raw", (entry or {}).get("vertical"))):
                if role in files and original and self._abs(files[role]).exists():
                    cur = self._abs(files[role])
                    dest = unique_path(self.folder / original, allow=cur)
                    if cur != dest:
                        move_with_retry(cur, dest)
                    if dest.name != original:
                        back[role] = dest.name
            old = rev.pop(clip_id, None) or {}
            keep = {}
            if back:
                keep["files"] = back
            if (old.get("twitch") or {}).get("state") == "done":  # it stays on Twitch; don't make it twice
                keep["twitch"] = old["twitch"]
            keep.update({k: old[k] for k in CARRIED if k in old})  # a trim not made yet, or one already made
            if keep:
                rev[clip_id] = {"status": "new", **keep}
            self._save_review(rev)

    def set_trim(self, clip_id: str, start: float | None, end: float | None) -> dict | None:
        """Mark where a clip should start and end; Keep makes the cut. None/None removes it."""
        with self.lock:
            rev = self._review()
            r = rev.get(clip_id, {})
            if r.get("status", "new") != "new":
                raise ValueError("Trim a clip before keeping it. To trim a kept clip, put it back to review first.")
            full = round(shorts.duration(self.current_path(clip_id)), 3)
            if start is None and end is None or (start <= 0.05 and end >= full - 0.05):
                r.pop("trim", None)
            else:
                start, end = max(0.0, float(start)), min(full, float(end))
                if end - start < 1:
                    raise ValueError("Keep at least 1 second of the clip.")
                r["trim"] = {"start": round(start, 3), "end": round(end, 3), "full": full}
            r.setdefault("status", "new")
            rev[clip_id] = r
            self._save_review(rev)
            return r.get("trim")

    def twitch_window(self, r: dict) -> tuple[int, int]:
        """(seconds before the marker where the Twitch clip ends, its length) for a clip's trim."""
        cut_end, length = r.get("cut_end", 0.0), r.get("length")
        t = r.get("trim")
        if t:  # not made yet
            cut_end += t["full"] - t["end"]
            length = t["end"] - t["start"]
        if length is None:
            length = self.cfg.get("twitch", {}).get("clip_seconds", 30)
        return round(cut_end), max(5, min(60, round(length)))

    # ---- captions (checked and edited before Keep)

    def _caption_summary(self, r: dict) -> dict | None:
        c = r.get("captions")
        if not c:
            return None
        if c.get("state") == "done" and c.get("gen") != r.get("length"):
            return None  # made before a trim was cut: out of date
        return {"state": c.get("state"), "error": c.get("error"), "edited": bool(c.get("edited")),
                "v": c.get("v", 0), "custom": bool(r.get("caption_style"))}

    def caption_cfg(self, r: dict) -> dict:
        return {**self.shorts, **(r.get("caption_style") or {})}

    def captions(self, clip_id: str) -> dict:
        """Everything the caption editor needs for one clip."""
        with self.lock:
            r = self._review().get(clip_id, {})
            summary = self._caption_summary(r) or {"state": None, "v": 0}
            c = r.get("captions") or {}
            cfg = self.caption_cfg(r)
            return {**summary, "id": clip_id, "enabled": bool(self.shorts.get("enabled")),
                    "words": c.get("words", []) if summary.get("state") == "done" else [],
                    "full": c.get("full"),
                    "style": {k: cfg.get(k) for k in (*STYLE_KEYS, "font", "max_chars", "burn_captions")},
                    "defaults": {k: self.shorts.get(k) for k in STYLE_KEYS},
                    "custom_keys": sorted((r.get("caption_style") or {}).keys())}

    def request_captions(self, clip_id: str, again: bool = False) -> None:
        if not (shorts and self.shorts.get("enabled")):
            raise ValueError("Captions are off in Settings (Shorts).")
        with self.lock:
            rev = self._review()
            r = rev.get(clip_id, {})
            if r.get("status", "new") not in ("new", "kept"):
                return
            if not again and self._caption_summary(r) and r["captions"].get("state") in ("queued", "working", "done"):
                return
            if again and (r.get("captions") or {}).get("state") in ("queued", "working"):
                return
            v = (r.get("captions") or {}).get("v", 0) + 1
            r["captions"] = {"state": "queued", "v": v, "again": again}
            r.setdefault("status", "new")
            rev[clip_id] = r
            self._save_review(rev)
            self.caption_jobs.put(clip_id)

    def caption_worker(self) -> None:
        while True:
            clip_id = self.caption_jobs.get()
            try:
                with self.lock:
                    r = self._review().get(clip_id, {})
                    if (r.get("captions") or {}).get("state") != "queued":
                        continue
                    main = self.current_path(clip_id)
                    gen = r.get("length")
                self._set_captions(clip_id, {"state": "working"})
                try:
                    full = round(shorts.duration(main), 3)
                    words = shorts.transcribe(main, self.shorts)
                except ImportError:
                    raise RuntimeError("Captions need faster-whisper. See the README's Captions section.")
                with self.lock:
                    rev = self._review()
                    r = rev.get(clip_id)
                    if not r or (r.get("captions") or {}).get("state") != "working":
                        continue
                    again = r["captions"].get("again")
                    if r.get("length") != gen:  # a trim was cut meanwhile: start over on the new file
                        r["captions"] = {"state": "queued", "v": r["captions"].get("v", 0) + 1, "again": again}
                        self._save_review(rev)
                        self.caption_jobs.put(clip_id)
                        continue
                    r["captions"] = {"state": "done", "words": [[round(w.start, 3), round(w.end, 3), w.text] for w in words],
                                     "full": full, "gen": gen, "edited": False, "v": r["captions"].get("v", 0) + 1}
                    if again:  # the vertical may have been made from edited captions
                        self._stale_vertical(r)
                    self._save_review(rev)
            except Exception as e:
                self._set_captions(clip_id, {"state": "error", "error": str(e)[:300]})

    def _set_captions(self, clip_id: str, upd: dict) -> None:
        with self.lock:
            rev = self._review()
            r = rev.get(clip_id)
            if r and r.get("captions"):
                c = r["captions"]
                c.update(upd)
                c["v"] = c.get("v", 0) + 1
                self._save_review(rev)

    def _stale_vertical(self, r: dict) -> None:
        """A kept clip whose vertical was made with other captions: offer to make it again."""
        job = r.get("job") or {}
        if r.get("status") != "kept" or not self.shorts.get("enabled"):
            return
        if job.get("state") == "done":
            r["job"] = {"state": "stale", "trimmed": job.get("trimmed")}
        elif job.get("state") == "working" and job.get("step") == "shorts":
            job["recheck"] = True  # being made from the old captions: say so when it finishes

    def _editable_captions(self, rev: dict, clip_id: str) -> tuple[dict, dict]:
        r = rev.get(clip_id, {})
        if not self._caption_summary(r) or r["captions"].get("state") != "done":
            raise ValueError("The captions aren't ready yet.")
        return r, r["captions"]

    def edit_caption_line(self, clip_id: str, i0: int, i1: int, old: str, text: str) -> None:
        """Replace words i0..i1 (one caption line) with `text`. Same number of words: each keeps its
        timing; otherwise the line's time is shared out by word length. Empty text removes the line."""
        text = " ".join(str(text).split())[:300]
        with self.lock:
            rev = self._review()
            r, c = self._editable_captions(rev, clip_id)
            words = c["words"]
            if not (0 <= i0 < i1 <= len(words)) or " ".join(w[2] for w in words[i0:i1]) != old:
                raise ValueError("The captions changed meanwhile. Try that edit again.")
            new = text.split()
            span = words[i0:i1]
            if len(new) == len(span):
                repl = [[w[0], w[1], t] for w, t in zip(span, new)]
            else:
                s0, s1 = span[0][0], span[-1][1]
                weights = [len(t) + 1 for t in new]
                total, at, repl = sum(weights), s0, []
                for t, wgt in zip(new, weights):
                    end = at + (s1 - s0) * wgt / total
                    repl.append([round(at, 3), round(end, 3), t])
                    at = end
            c["words"] = words[:i0] + repl + words[i1:]
            c["edited"] = True
            c["v"] = c.get("v", 0) + 1
            self._stale_vertical(r)
            self._save_review(rev)

    def set_caption_style(self, clip_id: str, style: dict | None) -> None:
        """Per-clip caption changes; keys not given keep the Settings value. None goes back to Settings."""
        clean = {}
        for k, val in (style or {}).items():
            if k not in STYLE_KEYS:
                continue
            kind, lo, hi = STYLE_KEYS[k]
            if kind is bool:
                clean[k] = bool(val)
            elif kind is str:
                if not re.fullmatch(r"#[0-9A-Fa-f]{6}", str(val)):
                    raise ValueError("Pick a color like #FFD43B.")
                clean[k] = str(val).upper()
            else:
                clean[k] = kind(max(lo, min(hi, kind(float(val)))))
                if kind is float:
                    clean[k] = round(clean[k], 3)
        with self.lock:
            rev = self._review()
            r = rev.get(clip_id, {})
            if r.get("status", "new") not in ("new", "kept"):
                raise ValueError("This clip can't be changed.")
            clean = {k: v for k, v in clean.items() if v != self.shorts.get(k)}
            if clean:
                r["caption_style"] = clean
            else:
                r.pop("caption_style", None)
            if r.get("captions"):
                r["captions"]["v"] = r["captions"].get("v", 0) + 1
            r.setdefault("status", "new")
            self._stale_vertical(r)
            rev[clip_id] = r
            self._save_review(rev)

    def _shift_captions(self, r: dict, start: float, end: float) -> None:
        """After cutting a clip to start..end, keep the caption words inside it, retimed."""
        c = r.get("captions")
        if not c or c.get("state") != "done" or c.get("gen") != r.get("length"):
            return
        words = []
        for s0, s1, t in c["words"]:
            if s1 > start + 0.05 and s0 < end - 0.05:
                words.append([round(max(0.0, s0 - start), 3), round(min(end, s1) - start, 3), t])
        c["words"], c["full"] = words, round(end - start, 3)
        c["v"] = c.get("v", 0) + 1

    def delete(self, clip_id: str) -> None:
        with self.lock:
            rev, entry = self._review(), self._journal().get(clip_id)
            for rel in self._files(clip_id, entry, rev.get(clip_id, {})).values():
                p = self._abs(rel)
                if p.exists():
                    send_to_recycle_bin(p)
            rev[clip_id] = {"status": "deleted"}
            self._save_review(rev)

    # ---- Twitch clips (made from the VOD at the clip's marker)

    def _twitch_ready(self, entry: dict | None) -> bool:
        m = (entry or {}).get("twitch") or {}
        return bool(self.twitch and self.twitch.connected and self.cfg.get("twitch", {}).get("clip_on_keep", True)
                    and m.get("vod_id") and isinstance(m.get("position"), int))

    def make_twitch_clip(self, clip_id: str) -> None:
        """The Twitch clip button / Try again."""
        with self.lock:
            rev, entry = self._review(), self._journal().get(clip_id)
            r = rev.get(clip_id, {})
            if r.get("status") != "kept":
                raise ValueError("Keep the clip first.")
            m = (entry or {}).get("twitch") or {}
            if not (m.get("vod_id") and isinstance(m.get("position"), int)):
                raise ValueError("This clip has no Twitch VOD marker to clip from.")
            if not (self.twitch and self.twitch.connected):
                raise ValueError("Connect Twitch in Settings first.")
            if (r.get("twitch") or {}).get("state") in ("queued", "working", "done"):
                return
            r["twitch"] = {"state": "queued"}
            self._save_review(rev)
            self.twitch_jobs.put(clip_id)

    def _set_twitch(self, clip_id: str, state: dict) -> None:
        with self.lock:
            rev = self._review()
            if clip_id in rev:
                rev[clip_id]["twitch"] = state
                self._save_review(rev)

    def twitch_worker(self) -> None:
        while True:
            clip_id = self.twitch_jobs.get()
            self.twitch_busy = True
            try:
                with self.lock:
                    r, entry = self._review().get(clip_id, {}), self._journal().get(clip_id) or {}
                if r.get("status") != "kept" or (r.get("twitch") or {}).get("state") == "done":
                    continue
                m = entry.get("twitch") or {}
                self._set_twitch(clip_id, {"state": "working"})
                title = r.get("title") or f"Clip from {datetime.fromisoformat(entry['time']):%b %d}".replace(" 0", " ")
                # The marker went down when the local clip was saved, so the Twitch clip ends there,
                # less anything trimmed off the end, and is as long as the trimmed clip.
                cut_end, seconds = self.twitch_window(r)
                c = self.twitch.clip_from_vod(m["vod_id"], max(seconds, m["position"] - cut_end), seconds, title)
                self._set_twitch(clip_id, {"state": "done", **c})
            except Exception as e:
                self._set_twitch(clip_id, {"state": "error", "error": str(e)[:300]})
            finally:
                self.twitch_busy = not self.twitch_jobs.empty()

    def reveal(self, clip_id: str) -> None:
        try:
            p = self.current_path(clip_id)
        except FileNotFoundError:
            p = self.folder
        subprocess.Popen(["explorer", "/select,", str(p)] if p.is_file() else ["explorer", str(self.folder)])

    # ---- captions + vertical (one at a time, in the background)

    def resume_jobs(self) -> None:
        with self.lock:
            rev, changed = self._review(), False
            for clip_id, r in rev.items():
                if r.get("status") == "kept" and (r.get("job") or {}).get("state") in ("queued", "working"):
                    self.jobs.put(clip_id)
                if (r.get("captions") or {}).get("state") in ("queued", "working"):
                    r["captions"]["state"] = "queued"
                    self.caption_jobs.put(clip_id)
                    changed = True
                tstate = (r.get("twitch") or {}).get("state")
                if r.get("status") == "kept" and tstate == "queued":
                    self.twitch_jobs.put(clip_id)
                elif tstate == "working":  # it may exist on Twitch already: don't post it twice
                    r["twitch"] = {"state": "error", "error": "Lawn Mower closed while making this Twitch clip. "
                                   "Check your channel's clips before trying again."}
                    changed = True
            if changed:
                self._save_review(rev)

    def _set_job(self, clip_id: str, job: dict, files: dict | None = None) -> None:
        with self.lock:
            rev = self._review()
            r = rev.get(clip_id)
            if not r or r.get("status") != "kept":
                return
            r["job"] = job
            if files:
                r.setdefault("files", {}).update(files)
            self._save_review(rev)

    def worker(self) -> None:
        while True:
            clip_id = self.jobs.get()
            self.busy = True
            try:
                self._run_job(clip_id)
            except Exception as e:
                self._set_job(clip_id, {"state": "error", "error": str(e)[:300]})
            finally:
                self.busy = not self.jobs.empty()

    def _run_job(self, clip_id: str) -> None:
        with self.lock:
            r = self._review().get(clip_id, {})
            if r.get("status") != "kept":
                return
        if r.get("trim"):
            self._set_job(clip_id, {"state": "working", "step": "trim"})
            self._apply_trim(clip_id)
        if not self.shorts.get("enabled"):
            with self.lock:
                r = self._review().get(clip_id, {})
            if r.get("status") == "kept":
                self._set_job(clip_id, {"state": "done", "trimmed": bool(r.get("length"))})
            return
        with self.lock:
            r = self._review().get(clip_id, {})
            if r.get("status") != "kept":
                return
            files = self._files(clip_id, self._journal().get(clip_id), r)
            main = self._abs(files["main"])
            vraw = self._abs(files["vertical_raw"]) if "vertical_raw" in files else None
            if vraw and not vraw.exists():
                vraw = None
            cfg = self.caption_cfg(r)
            stored = r["captions"] if self._caption_summary(r) and r["captions"].get("state") == "done" else None
        self._set_job(clip_id, {"state": "working", "step": "shorts"})
        tag = uuid.uuid4().hex[:8]
        tmp_srt = main.parent / f".{tag}.srt.tmp"
        tmp_vert = main.parent / f".{tag}.vertical.tmp.mp4"
        try:
            if stored:  # checked (and maybe edited) in review
                words = [shorts.Word(*w) for w in stored["words"]]
            else:
                try:
                    words = shorts.transcribe(main, self.shorts)
                except ImportError:  # faster-whisper not installed: vertical without captions
                    words = []
                with self.lock:  # keep them, so they can be edited later
                    rev = self._review()
                    rr = rev.get(clip_id)
                    if rr and rr.get("status") == "kept" and words:
                        rr["captions"] = {"state": "done", "words": [[round(w.start, 3), round(w.end, 3), w.text] for w in words],
                                          "full": round(shorts.duration(main), 3), "gen": rr.get("length"), "edited": False,
                                          "v": (rr.get("captions") or {}).get("v", 0) + 1}
                        self._save_review(rev)
            vwords = words
            if vraw and words:
                # Both recordings end when the clip was saved: line the vertical's captions up by the end.
                off = shorts.duration(vraw) - shorts.duration(main)
                vwords = [shorts.Word(max(0.0, w.start + off), max(0.0, w.end + off), w.text) for w in words if w.end + off > 0]
            shorts.write_srt(words, tmp_srt)
            shorts.make_vertical(vraw or main, vwords, tmp_vert, cfg)
            with self.lock:  # the clip may have been renamed, moved back or deleted meanwhile
                r = self._review().get(clip_id, {})
                if r.get("status") != "kept":
                    return
                main = self._abs(self._files(clip_id, None, r)["main"])
                done = {}
                for role, tmp in (("srt", tmp_srt), ("vertical", tmp_vert)):
                    dest = main.parent / ROLE_NAMES[role].format(stem=main.stem, ext="")
                    os.replace(tmp, dest)  # replaces an earlier version of this clip's file
                    done[role] = dest.relative_to(self.folder).as_posix()
                state = "stale" if (r.get("job") or {}).get("recheck") else "done"
                self._set_job(clip_id, {"state": state, "words": len(words), "trimmed": bool(r.get("length"))}, done)
        finally:
            for t in (tmp_srt, tmp_vert):
                t.unlink(missing_ok=True)

    def _apply_trim(self, clip_id: str) -> None:
        """Cut a kept clip (and its vertical recording) to its trim. The untrimmed files go to the
        Recycle Bin, so a trim can be undone from there."""
        with self.lock:
            r = self._review().get(clip_id, {})
            t = r.get("trim")
            files = self._files(clip_id, self._journal().get(clip_id), r)
            main = self._abs(files["main"])
            vraw = self._abs(files["vertical_raw"]) if "vertical_raw" in files else None
        tag = uuid.uuid4().hex[:8]
        tmp_main = main.parent / f".{tag}.trim{main.suffix}"
        tmp_v = vraw.parent / f".{tag}.trim-v{vraw.suffix}" if vraw and vraw.exists() else None
        try:
            shorts.cut(main, t["start"], t["end"], tmp_main)
            if tmp_v:
                # Both recordings end at the moment of saving, so line the vertical up by its end.
                vfull = shorts.duration(vraw)
                vs, ve = vfull - (t["full"] - t["start"]), vfull - (t["full"] - t["end"])
                if ve - vs >= 1 and ve > 0:
                    shorts.cut(vraw, max(0.0, vs), ve, tmp_v)
                else:
                    tmp_v = None
            with self.lock:  # it may have been put back or deleted meanwhile
                rev = self._review()
                r = rev.get(clip_id, {})
                if r.get("status") != "kept" or r.get("trim") != t:
                    return
                files = self._files(clip_id, None, r)
                for role, tmp in (("main", tmp_main), ("vertical_raw", tmp_v)):
                    if tmp and role in files:
                        dest = self._abs(files[role])
                        send_to_recycle_bin(dest)
                        move_with_retry(tmp, dest)
                self._shift_captions(r, t["start"], t["end"])
                r["cut_end"] = r.get("cut_end", 0.0) + (t["full"] - t["end"])
                r["length"] = round(t["end"] - t["start"], 3)
                if r.get("captions", {}).get("state") == "done":
                    r["captions"]["gen"] = r["length"]
                r.pop("trim", None)
                self._save_review(rev)
        finally:
            for tmp in (tmp_main, tmp_v):
                if tmp:
                    tmp.unlink(missing_ok=True)
