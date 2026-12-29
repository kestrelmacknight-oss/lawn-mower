"""Lawn Mower: it gets clips.

One window and a tray icon for the whole clipping setup: the Live tab shows what the
clipper hears (OBS, chat, your mic) and has Clip now / Pause; the Clips tab is where
you keep or delete what it caught. Closing the window leaves it running in the tray.

  python lawnmower.py            open the window
  python lawnmower.py --tray     start in the tray (for the Stream Deck go-live button)
  python lawnmower.py --clips    open on the Clips tab
  python lawnmower.py --dry-run  detect and log, but never save clips

Copyright (c) 2026 GryphonHeart LLC. All rights reserved.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import logging
import mimetypes
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import importlib.util
import shutil

import autoclipper as ac
import history
import review
import settings
import shorts

APP_NAME = "Lawn Mower"
VERSION = "1.6.0"
COMPANY = "GryphonHeart LLC"
HERE = Path(__file__).resolve().parent
ASSETS = HERE / "assets"
PORT = 47812
LOCK_PORT = 47811  # shared with autoclipper.py, so only one clipper ever runs
log = ac.log


# --------------------------------------------------------------------------- activity feed

class ActivityLog(logging.Handler):
    """Keeps the latest log lines for the Live tab."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: deque[dict] = deque(maxlen=80)
        self.seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        self.seq += 1
        self.lines.append({"seq": self.seq, "time": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                           "level": record.levelname.lower(), "msg": record.getMessage()})


# --------------------------------------------------------------------------- the clipper, on its own thread

class Core:
    def __init__(self, cfg: dict, args):
        self.cfg = cfg
        self.config_path = args.config
        self.app = ac.App(cfg, argparse.Namespace(dry_run=args.dry_run, tune=False))
        self.app.app_mode = True
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="clipper", daemon=True)
        self.store: review.Store | None = None
        self.store_lock = threading.Lock()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.app.run())
        except Exception:
            log.exception("The clipper stopped with an error.")

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self.app.stop.set)
            self.thread.join(5)

    def call(self, fn, *a):
        """Run fn on the clipper's thread and return its result."""
        fut = asyncio.run_coroutine_threadsafe(self._call(fn, *a), self.loop)
        return fut.result(5)

    @staticmethod
    async def _call(fn, *a):
        return fn(*a)

    def get_store(self) -> review.Store | None:
        """The clip store, once the clip folder is known (set in config, or after the first clip)."""
        with self.store_lock:
            if self.store is None:
                folder = review.find_clip_folder(self.cfg)
                if folder:
                    self.store = review.Store(folder, self.cfg, self.app.twitch)
                    threading.Thread(target=self.store.worker, name="shorts", daemon=True).start()
                    threading.Thread(target=self.store.twitch_worker, name="twitch-clips", daemon=True).start()
                    threading.Thread(target=self.store.caption_worker, name="captions", daemon=True).start()
                    self.store.resume_jobs()
            return self.store

    def settings_payload(self) -> dict:
        inputs = set(self.app.audio.seen_inputs)
        if self.cfg["audio"]["input"]:
            inputs.add(self.cfg["audio"]["input"])
        return {"sections": settings.SECTIONS, "values": settings.values(self.cfg, for_ui=True),
                "secrets": settings.secrets_saved(self.cfg), "inputs": sorted(inputs, key=str.lower)}

    def test_obs(self, url: str, password: str | None) -> dict:
        url = settings.check_obs_url(url or "")
        if password is None:
            password = self.cfg["obs"]["password"]  # the box was left empty: test the saved one
        fut = asyncio.run_coroutine_threadsafe(ac.test_obs(url, password), self.loop)
        return fut.result(15)

    def setup(self, recheck: bool = False) -> dict:
        """The Live tab's "Finish setting up" checklist: what's missing, and how to fix each item.
        level: "need" (no clips without it), "recommended", or "optional"; done: True, False or None (can't tell yet)."""
        a, cfg = self.app, self.cfg
        if recheck and a.obs:
            try:  # e.g. after turning the Replay Buffer on in OBS's settings
                asyncio.run_coroutine_threadsafe(a.probe_obs(), self.loop).result(5)
            except Exception:
                pass
        probe = a.obs_probe if a.obs else {}
        login = (a.twitch.token or {}).get("login") if a.twitch.connected else None
        items = []

        def add(key, level, done, title, detail, action=None):
            items.append({"key": key, "level": level, "done": done, "title": title, "detail": detail, "action": action})

        add("obs", "need", a.obs is not None, "Connect to OBS",
            a.obs_error or "Lawn Mower saves clips through OBS's WebSocket server.",
            {"label": "Set up OBS", "setting": "obs.password", "guide": True})
        rb = probe.get("rb") if a.obs else None
        add("rb", "need", rb, "Turn on OBS's Replay Buffer",
            "Clips come from it. In OBS: Settings > Output > Replay Buffer > Enable Replay Buffer, "
            "set to 60-90 seconds. Then click Check again." if rb is False else "On." if rb else "Checked once OBS is connected.",
            {"label": "Check again", "recheck": True})
        secs = probe.get("rb_seconds")
        if rb and secs and secs < 45:
            add("rb_len", "recommended", False, f"Make the Replay Buffer longer than {secs} seconds",
                "Chat reacts 5-15 seconds after a moment, so 60-90 seconds keeps the moment in the clip. "
                "In OBS: Settings > Output > Replay Buffer > Maximum Replay Time.", {"label": "Check again", "recheck": True})
        chan = cfg["twitch"]["channel"]
        if cfg["chat"]["enabled"]:
            add("channel", "recommended", bool(chan), "Add your Twitch channel",
                "Busy chat and !clip only work when Lawn Mower knows which chat to read." if not chan else f"Reading chat for #{chan}.",
                {"label": f"Use {login}", "set": {"twitch.channel": login}} if login and not chan
                else {"label": "Add channel", "setting": "twitch.channel"})
        if cfg["audio"]["enabled"]:
            inputs = probe.get("inputs")
            src = cfg["audio"]["input"]
            ok = None if inputs is None else src in inputs
            add("mic", "recommended", ok, "Pick your mic source",
                f"Lawn Mower listens to \"{src}\" for loud moments, but OBS has no source by that name."
                if ok is False else f"Listening to \"{src}\"." if ok else "Checked once OBS is connected.",
                {"label": "Pick mic", "setting": "audio.input"})
        add("twitch", "optional", a.twitch.connected, "Connect Twitch",
            "Puts a marker on your VOD at each clip, and makes a Twitch clip when you keep one."
            if not a.twitch.connected else f"Connected as {login}.", {"label": "Connect", "setting": "twitch._account"})
        ff = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        add("ffmpeg", "recommended", ff, "Install ffmpeg",
            "Trimming, captions and vertical videos need it. In a terminal: winget install Gyan.FFmpeg, "
            "then restart Lawn Mower." if not ff else "Found.", {"label": "Copy the command", "copy": "winget install Gyan.FFmpeg"})
        if cfg.get("shorts", {}).get("enabled", True):
            fw = importlib.util.find_spec("faster_whisper") is not None
            add("captions", "optional", fw, "Install captions",
                "Captions need faster-whisper. In a terminal, in Lawn Mower's folder: pip install -r requirements.txt"
                if not fw else "Ready.", {"label": "Copy the command", "copy": "pip install -r requirements.txt"})
        items.sort(key=lambda i: ("need", "recommended", "optional").index(i["level"]))
        complete = all(i["done"] is True for i in items if i["level"] != "optional")
        return {"items": items, "complete": complete,
                "missing": sum(1 for i in items if i["level"] != "optional" and i["done"] is not True)}

    def save_settings(self, raw: dict) -> list[str]:
        changes = settings.clean(raw)
        store = self.store
        new_folder = changes.get(("clips", "folder"))
        folder_changes = new_folder is not None and new_folder != self.cfg["clips"]["folder"]
        if folder_changes and store and (store.busy or not store.jobs.empty()):
            raise ValueError("Captions + vertical are still being made; change the clip folder when they're done.")

        def apply():  # on the clipper's thread, so nothing reads half-changed settings
            changed = settings.save(self.config_path, self.cfg, changes)
            if changed:
                self.app.apply_settings()
            return changed
        changed = self.call(apply)
        if folder_changes:
            with self.store_lock:
                self.store = None  # made again from the new folder on next use
        elif store:
            store.shorts = shorts.settings(self.cfg)
        return changed

    def live(self, activity: ActivityLog, since: int) -> dict:
        a, now = self.app, time.monotonic()
        au, ch = a.audio, a.chat
        mic_fresh = now - au.level_t < 1.5
        loud, base, need = au.last if au.last else (None, None, None)
        if need is None:
            need = au.c["min_db"]
        c_score, c_base, c_need, c_users = ch.last if ch.last else (0, 0, ch.c["min_score"], 0)
        try:
            recent = list(ch.recent)[-12:]
        except RuntimeError:
            recent = []
        if not a.obs:
            state = "no_obs"
        elif not a.streaming:
            state = "offline"
        elif not a.rb_active:
            state = "no_rb"
        elif a.paused:
            state = "paused"
        else:
            state = "watching"
        pending = None
        if a.pending:
            pending = {"detail": "; ".join(r["detail"] for r in a.pending.reasons),
                       "in": max(0, round(a.pending.due - now))}
        cooldown = max(0, round(a.cfg["clips"]["cooldown_seconds"] - (now - a.last_save)))
        store = self.store
        return {
            "state": state, "obs": a.obs is not None, "obs_error": None if a.obs else a.obs_error,
            "obs_url": a.cfg["obs"]["url"], "chat_connected": a.chat_connected,
            "streaming": a.streaming, "rb": a.rb_active, "paused": a.paused, "dry_run": a.args.dry_run,
            "session_clips": a.session_clips, "clips_filed": a.clips_filed,
            "jobs_busy": bool(store and (store.busy or not store.jobs.empty())),
            "twitch": {"connected": a.twitch.connected, "login": (a.twitch.token or {}).get("login"),
                       "markers": a.cfg["twitch"]["markers"]},
            "pending": pending, "cooldown": cooldown,
            "mic": {"enabled": a.cfg["audio"]["enabled"], "input": a.cfg["audio"]["input"], "fresh": mic_fresh,
                    "level": round(au.level, 1) if mic_fresh else None,
                    "normal": None if base is None else round(base, 1), "needed": round(need, 1),
                    "best": None if not au.best else round(au.best[1], 1)},
            "chat": {"enabled": a.cfg["chat"]["enabled"], "channel": a.cfg["twitch"]["channel"],
                     "score": c_score, "normal": round(c_base, 1), "needed": round(c_need, 1),
                     "chatters": c_users, "min_chatters": a.cfg["chat"]["min_users"],
                     "messages": ch.n_messages, "command": a.cfg["chat"]["clip_command"],
                     "recent": [{"name": m.name, "text": m.text, "ago": round(now - m.t)} for m in recent]},
            "activity": [l for l in list(activity.lines) if l["seq"] > since],
        }


# --------------------------------------------------------------------------- local server for the window

class Handler(BaseHTTPRequestHandler):
    core: Core
    activity: ActivityLog
    ui: "Ui"

    def log_message(self, *args):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path: Path, ctype: str):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self, post: bool) -> bool:
        """Only Lawn Mower's own window (and a second launch) may use this server, not web pages
        open in a browser: they could otherwise change settings or point it at another OBS."""
        ok_hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        if self.headers.get("Host") not in ok_hosts:  # DNS rebinding
            return False
        if post:
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in ok_hosts}:
                return False
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return False  # forces a CORS preflight from any web page, which we never answer
        return True

    def do_GET(self):
        if not self.allowed(post=False):
            return self.send_json({"ok": False, "error": "forbidden"}, 403)
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/":
                self.send_file(HERE / "lawnmower.html", "text/html; charset=utf-8")
            elif u.path == "/icon.png":
                self.send_file(ASSETS / "icon.png", "image/png")
            elif u.path == "/api/info":
                self.send_json({"name": APP_NAME, "version": VERSION, "company": COMPANY,
                                "year": max(2026, datetime.now().year)})
            elif u.path == "/api/live":
                self.send_json(self.core.live(self.activity, int(q.get("since", ["0"])[0] or 0)))
            elif u.path == "/api/settings":
                self.send_json(self.core.settings_payload())
            elif u.path == "/api/setup":
                self.send_json(self.core.setup(recheck=q.get("recheck", ["0"])[0] == "1"))
            elif u.path == "/api/twitch":
                self.send_json(self.core.app.twitch.status())
            elif u.path == "/api/history":
                self.send_json({"streams": history.streams(HERE / "history.jsonl", self.core.cfg),
                                "status_minutes": self.core.cfg["log"]["status_minutes"]})
            elif u.path == "/api/clips":
                store = self.core.get_store()
                if store is None:
                    self.send_json({"folder": None, "clips": []})
                else:
                    self.send_json({"folder": str(store.folder), "clips": store.clips(),
                                    "captions_enabled": bool(store.shorts.get("enabled"))})
            elif u.path == "/api/captions":
                store = self.core.get_store()
                if store is None:
                    raise FileNotFoundError
                self.send_json(store.captions(q.get("id", [""])[0]))
            elif u.path.startswith("/video/"):
                store = self.core.get_store()
                if store is None:
                    raise FileNotFoundError
                role = q.get("role", ["main"])[0]
                self.send_video(store.current_path(urllib.parse.unquote(u.path[7:]), role))
            else:
                self.send_error(404)
        except (ConnectionError, BrokenPipeError):
            pass
        except FileNotFoundError:
            self.send_error(404)
        except PermissionError:
            self.send_error(403)

    def send_video(self, path: Path):
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if m:
            s, e = m.groups()
            if s:
                start, end = int(s), (int(e) if e else size - 1)
            elif e:
                start = max(0, size - int(e))
        end = min(end, size - 1)
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as f:  # opened per request and closed after, so Keep/Delete can move it
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_POST(self):
        if not self.allowed(post=True):
            return self.send_json({"ok": False, "error": "forbidden"}, 403)
        u = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            body = {}
        try:
            if u.path == "/api/show":  # another launch asked us to come forward
                self.ui.show(body.get("tab"))
                return self.send_json({"ok": True})
            if u.path == "/api/obs/test":
                return self.send_json(self.core.test_obs(body.get("url"), body.get("password")))
            if u.path == "/api/clipnow":
                err = self.core.call(self.core.app.clip_now)
                return self.send_json({"ok": err is None, "error": err}, 200 if err is None else 409)
            if u.path == "/api/pause":
                self.core.call(self.core.app.set_paused, bool(body.get("paused")))
                self.ui.refresh_tray()
                return self.send_json({"ok": True, "paused": self.core.app.paused})
            if u.path == "/api/settings":
                changed = self.core.save_settings(body.get("values") or {})
                return self.send_json({"ok": True, "changed": changed, **self.core.settings_payload()})
            if u.path == "/api/twitch/connect":
                d = self.core.app.twitch.start_sign_in()
                webbrowser.open(d["url"])
                return self.send_json({"ok": True, **self.core.app.twitch.status()})
            if u.path == "/api/twitch/cancel":
                self.core.app.twitch.cancel_sign_in()
                return self.send_json({"ok": True, **self.core.app.twitch.status()})
            if u.path == "/api/twitch/disconnect":
                self.core.app.twitch.disconnect()
                return self.send_json({"ok": True, **self.core.app.twitch.status()})
            if u.path == "/api/open-url":  # Twitch links open in your browser, nothing else
                url = str(body.get("url", ""))
                if not re.match(r"^https://(www\.|clips\.|dashboard\.)?twitch\.tv/", url):
                    raise ValueError("Only Twitch links can be opened.")
                webbrowser.open(url)
                return self.send_json({"ok": True})
            if u.path == "/api/browse-folder":
                return self.send_json({"ok": True, "folder": self.ui.pick_folder(body.get("start") or "")})
            if u.path == "/api/open-folder":
                store = self.core.get_store()
                if store:
                    subprocess.Popen(["explorer", str(store.folder)])
                return self.send_json({"ok": bool(store)})
            m = re.match(r"^/api/captions/(make|again|line|style)$", u.path)
            if m:
                store = self.core.get_store()
                if store is None:
                    raise FileNotFoundError("No clip folder yet.")
                clip_id, action = str(body["id"]), m.group(1)
                if action in ("make", "again"):
                    store.request_captions(clip_id, again=action == "again")
                elif action == "line":
                    store.edit_caption_line(clip_id, int(body["i0"]), int(body["i1"]), str(body["old"]), str(body["text"]))
                else:
                    store.set_caption_style(clip_id, body.get("style"))
                return self.send_json({"ok": True, "captions": store.captions(clip_id), "clips": store.clips()})
            m = re.match(r"^/api/clip/(keep|unkeep|delete|reveal|process|twitch|trim)$", u.path)
            if not m:
                return self.send_error(404)
            store = self.core.get_store()
            if store is None:
                raise FileNotFoundError("No clip folder yet.")
            clip_id, action = body["id"], m.group(1)
            if action == "keep":
                store.keep(clip_id, str(body.get("title", "")).strip())
            elif action == "unkeep":
                store.unkeep(clip_id)
            elif action == "delete":
                store.delete(clip_id)
            elif action == "process":
                store.process(clip_id)
            elif action == "twitch":
                store.make_twitch_clip(clip_id)
            elif action == "trim":
                if body.get("clear"):
                    store.set_trim(clip_id, None, None)
                else:
                    store.set_trim(clip_id, float(body["start"]), float(body["end"]))
            else:
                store.reveal(clip_id)
            self.send_json({"ok": True, "clips": store.clips()})
        except Exception as e:
            self.send_json({"ok": False, "error": str(e)}, 500)


# --------------------------------------------------------------------------- window + tray

def set_window_icon(title: str) -> None:
    """pywebview can't set a window icon on Windows, so give its window ours directly."""
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    hwnd = user32.FindWindowW(None, title)
    if not hwnd:
        return
    ico = str(ASSETS / "lawnmower.ico")
    LR_LOADFROMFILE, IMAGE_ICON, WM_SETICON = 0x10, 1, 0x80
    for which, size in ((1, 32), (0, 16)):  # ICON_BIG, ICON_SMALL
        h = user32.LoadImageW(None, ico, IMAGE_ICON, size, size, LR_LOADFROMFILE)
        if h:
            user32.SendMessageW(hwnd, WM_SETICON, which, h)


def bring_to_front(title: str) -> None:
    """Raise the window over other apps. Not with pywebview's on_top: it sets TopMost from this
    thread while holding Python's lock, and the window's thread needs that lock to answer, so the
    whole app froze (seen at a stream's end). ctypes lets go of the lock during each call."""
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    hwnd = user32.FindWindowW(None, title)
    if not hwnd:
        return
    SWP_NOSIZE, SWP_NOMOVE, SWP_SHOWWINDOW = 0x1, 0x2, 0x40
    flags = SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
    # Windows won't otherwise let a background app come to the front: go topmost, then back.
    user32.SetWindowPos(hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, flags)  # HWND_TOPMOST
    user32.SetWindowPos(hwnd, ctypes.c_void_p(-2), 0, 0, 0, 0, flags)  # HWND_NOTOPMOST
    user32.SetForegroundWindow(hwnd)


class Ui:
    def __init__(self, core: Core, args):
        import pystray
        import webview
        from PIL import Image
        self.core, self.webview, self.pystray = core, webview, pystray
        self.quitting = False
        self.told_about_tray = False
        self.icon_set = False
        self.window = webview.create_window(
            APP_NAME, f"http://127.0.0.1:{PORT}/" + ("#clips" if args.clips else ""),
            width=1320, height=860, min_size=(980, 620), hidden=args.tray, background_color="#0f1115")
        self.window.events.closing += self.on_closing
        self.window.events.shown += self.on_shown
        self.images = {"on": Image.open(ASSETS / "tray.png"), "paused": Image.open(ASSETS / "tray-paused.png")}
        I = pystray.MenuItem
        self.tray = pystray.Icon("LawnMower", self.images["on"], APP_NAME, pystray.Menu(
            I("Open Lawn Mower", lambda: self.show(), default=True),
            I("Review clips", lambda: self.show("clips")),
            pystray.Menu.SEPARATOR,
            I("Clip now", self.tray_clip_now, enabled=lambda item: core.app.rb_active),
            I("Pause clipping", self.toggle_pause, checked=lambda item: core.app.paused),
            pystray.Menu.SEPARATOR,
            I("Quit", self.quit),
        ))
        core.app.on_review_ready = self.review_ready

    # ---- window

    def on_shown(self):
        if not self.icon_set:
            set_window_icon(APP_NAME)
            self.icon_set = True

    def on_closing(self):
        if self.quitting:
            return True
        self.window.hide()  # closing the window leaves Lawn Mower running in the tray
        if not self.told_about_tray:
            self.told_about_tray = True
            self.notify("Still running in the tray. Right-click the mower to quit.")
        return False

    def show(self, tab: str | None = None):
        w = self.window
        w.show()
        w.restore()
        bring_to_front(APP_NAME)
        if tab:
            w.evaluate_js(f"showTab({json.dumps(tab)})")

    def pick_folder(self, start: str) -> str | None:
        res = self.window.create_file_dialog(self.webview.FileDialog.FOLDER, directory=start or "")
        return res[0] if res else None

    def notify(self, msg: str):
        try:
            self.tray.notify(msg, APP_NAME)
        except Exception:
            pass

    def review_ready(self, n: int):
        """Called on the clipper's thread when a stream with clips ends."""
        self.notify(f"{n} clip{'s' if n != 1 else ''} from this stream {'are' if n != 1 else 'is'} ready to review.")
        threading.Thread(target=self.show, args=("clips",), daemon=True).start()

    # ---- tray

    def tray_clip_now(self):
        err = self.core.call(self.core.app.clip_now)
        if err:
            self.notify(err)

    def toggle_pause(self):
        self.core.call(self.core.app.set_paused, not self.core.app.paused)
        self.refresh_tray()
        try:
            self.window.evaluate_js("window.refreshLive && refreshLive()")
        except Exception:
            pass

    def refresh_tray(self):
        a = self.core.app
        self.tray.icon = self.images["paused" if a.paused else "on"]
        if not a.obs:
            status = "waiting for OBS"
        elif not a.streaming:
            status = "waiting for the stream"
        elif a.paused:
            status = "paused"
        else:
            status = f"watching, {a.session_clips} clip{'s' if a.session_clips != 1 else ''} so far"
        self.tray.title = f"{APP_NAME}: {status}"
        self.tray.update_menu()

    def tray_status_loop(self):
        while not self.quitting:
            try:
                self.refresh_tray()
            except Exception:
                pass
            time.sleep(2)

    def quit(self):
        if self.quitting:
            return
        self.quitting = True
        store = self.core.store
        busy = lambda: store and (store.busy or not store.jobs.empty() or store.twitch_busy)
        if busy():
            self.notify("Finishing clips in progress first; Lawn Mower closes when that's done.")
            for _ in range(600):
                if not busy():
                    break
                time.sleep(0.5)
        self.core.stop()
        self.tray.stop()
        self.window.destroy()

    # ---- run

    def run(self):
        threading.Thread(target=self.tray.run, name="tray", daemon=True).start()
        threading.Thread(target=self.tray_status_loop, name="tray-status", daemon=True).start()
        self.webview.start(private_mode=True)


# --------------------------------------------------------------------------- start

def ask_running_copy_to_show(tab: str | None) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/show", data=json.dumps({"tab": tab}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=3).read()
        return True
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=f"{APP_NAME}: it gets clips.")
    ap.add_argument("--config", type=Path, default=HERE / "config.toml")
    ap.add_argument("--tray", action="store_true", help="start in the tray, without opening the window")
    ap.add_argument("--clips", action="store_true", help="open on the Clips tab")
    ap.add_argument("--dry-run", action="store_true", help="detect and log, but never save clips")
    args = ap.parse_args()

    ac.setup_logging(verbose=False)
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        if args.tray:
            return 0  # already running; the go-live button has nothing to do
        if not ask_running_copy_to_show("clips" if args.clips else None):
            log.warning("Another clipper is running (autoclipper.py?), so Lawn Mower won't start.")
        return 0

    try:  # our own taskbar entry and icon, not Python's
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GryphonHeart.LawnMower")
    except Exception:
        pass
    activity = ActivityLog()
    log.addHandler(activity)
    threading.excepthook = lambda a: log.error("Error in %s: %s", a.thread.name if a.thread else "?", a.exc_value,
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    log.info("%s %s starting%s.", APP_NAME, VERSION, " (dry run)" if args.dry_run else "")

    if not args.config.exists():  # first run: start from the example, and show the window with what to set up
        example = HERE / "config.example.toml"
        if example.exists() and args.config == HERE / "config.toml":
            shutil.copyfile(example, args.config)
            log.info("First run: made config.toml from config.example.toml.")
        args.tray = False
    core = Core(ac.load_config(args.config), args)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        log.error("Could not open the local port %d for the window: %s", PORT, e)
        return 1
    server.daemon_threads = True
    ui = Ui(core, args)
    Handler.core, Handler.activity, Handler.ui = core, activity, ui
    threading.Thread(target=server.serve_forever, name="server", daemon=True).start()
    core.start()
    core.get_store()  # resume any captions + vertical jobs left from last time
    ui.run()  # returns after Quit
    log.info("%s stopped.", APP_NAME)
    logging.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
