"""Auto Clipper: the clipping engine behind Lawn Mower. Saves OBS Replay Buffer clips when
chat or your mic spikes. Lawn Mower (lawnmower.py) runs it with a window and a tray icon;
running this file on its own is mainly useful for --tune.

Runs in the background while you stream:
  * reads your Twitch chat anonymously and watches for bursts of activity,
  * watches your mic level through OBS's audio meters for shouts and big laughs,
  * lets chat force a clip with a command (default !clip),
then saves the OBS Replay Buffer and files the clip with the reason and a chat excerpt.

Usage:
  python autoclipper.py            normal run (settings in config.toml)
  python autoclipper.py --tune     print live chat/mic numbers every second, to tune thresholds
  python autoclipper.py --dry-run  detect and log, but never save clips
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import logging.handlers
import math
import random
import re
import shutil
import socket
import statistics
import sys
import time
import tomllib
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from websockets.asyncio.client import connect as ws_connect

import twitch as twitch_api

HERE = Path(__file__).resolve().parent
log = logging.getLogger("autoclipper")

DEFAULTS = {
    "obs": {"url": "ws://127.0.0.1:4455", "password": ""},
    "twitch": {"channel": "", "markers": True, "clip_on_keep": True, "clip_seconds": 30},
    "clips": {
        "folder": "",
        "cooldown_seconds": 30,
        "start_replay_buffer_with_stream": True,
        "stop_replay_buffer_with_stream": True,
        "exit_when_stream_ends": True,
        "chat_lines_in_journal": 15,
        "open_review_after_stream": True,
    },
    "chat": {
        "enabled": True,
        "window_seconds": 10,
        "baseline_seconds": 300,
        "multiplier": 3.0,
        "min_score": 6.0,
        "min_users": 3,
        "hype_bonus": 1.0,
        "max_messages_per_user": 3,
        "save_delay_seconds": 2,
        "clip_command": "!clip",
        "clip_command_who": "everyone",
        "ignore_users": [],
        "hype_words": [],
    },
    "audio": {
        "enabled": True,
        "input": "Mic/Aux",
        "min_db": -30.0,
        "jump_db": 14.0,
        "silence_db": -55.0,
        "baseline_seconds": 120,
        "save_delay_seconds": 8,
    },
    "log": {"status_minutes": 15},
}

EV_OUTPUTS = 1 << 6
EV_VENDORS = 1 << 9
VERTICAL_VENDOR = "vertical-mirror"  # the Vertical Mirror OBS plugin's vertical replay buffer
EV_INPUT_VOLUME_METERS = 1 << 16


# --------------------------------------------------------------------------- config

def load_config(path: Path) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
    if path.exists():
        with path.open("rb") as f:
            user = tomllib.load(f)
        for section, values in user.items():
            if isinstance(values, dict):
                cfg.setdefault(section, {}).update(values)
    else:
        log.warning("No %s found; using defaults.", path.name)
    return cfg


def setup_logging(verbose: bool) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # emoji in chat vs. a cp1252 console
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(HERE / "autoclipper.log", maxBytes=1_000_000,
                                              backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)


# --------------------------------------------------------------------------- OBS

class ObsError(Exception):
    pass


def obs_problem(e: Exception) -> str:
    """A connection failure, in words someone setting up OBS can act on."""
    if isinstance(e, ObsError):
        return str(e)
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return "No answer at that address. Is OBS running there, and is the port right?"
    if isinstance(e, ConnectionRefusedError) or getattr(e, "winerror", None) == 1225:
        return "OBS isn't running, or its WebSocket server is off (OBS: Tools > WebSocket Server Settings)."
    if isinstance(e, OSError):
        return f"Couldn't reach OBS at that address ({e.strerror or e})."
    if "uri" in type(e).__name__.lower() or "invalid" in str(e).lower():
        return "That OBS address doesn't look right. It should look like ws://127.0.0.1:4455."
    return f"Couldn't connect to OBS ({e})."


async def test_obs(url: str, password: str) -> dict:
    """Try an OBS connection without disturbing the running one: the Test connection button."""
    obs = Obs(url, password, lambda *a: None)
    try:
        await obs.connect(0)
        reader = asyncio.create_task(obs.run())
        try:
            v = await obs.request("GetVersion", timeout=5)
        finally:
            reader.cancel()
        return {"ok": True, "obs_version": v.get("obsVersion"), "websocket_version": v.get("obsWebSocketVersion")}
    except Exception as e:
        return {"ok": False, "error": obs_problem(e)}
    finally:
        await obs.close()


class Obs:
    """Minimal obs-websocket v5 client: requests plus an event callback."""

    def __init__(self, url: str, password: str, on_event):
        self.url, self.password, self.on_event = url, password, on_event
        self.ws = None
        self.pending: dict[str, asyncio.Future] = {}
        self.n = 0

    async def connect(self, subscriptions: int) -> None:
        self.ws = await ws_connect(self.url, max_size=None, open_timeout=5)
        hello = json.loads(await self.ws.recv())
        ident = {"rpcVersion": 1, "eventSubscriptions": subscriptions}
        auth = hello["d"].get("authentication")
        if auth:
            if not self.password:
                raise ObsError("OBS asks for a password. Add it in Settings > OBS.")
            secret = base64.b64encode(hashlib.sha256((self.password + auth["salt"]).encode()).digest()).decode()
            ident["authentication"] = base64.b64encode(
                hashlib.sha256((secret + auth["challenge"]).encode()).digest()).decode()
        await self.ws.send(json.dumps({"op": 1, "d": ident}))
        try:
            msg = json.loads(await self.ws.recv())
        except Exception as e:
            raise ObsError("OBS turned the password down. Copy it again from OBS (Show Connect Info).") from e
        if msg.get("op") != 2:
            raise ObsError("OBS did not accept the connection")

    async def run(self) -> None:
        """Read messages until the connection closes."""
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if msg["op"] == 7:
                    fut = self.pending.pop(msg["d"]["requestId"], None)
                    if fut and not fut.done():
                        fut.set_result(msg["d"])
                elif msg["op"] == 5:
                    try:
                        self.on_event(msg["d"]["eventType"], msg["d"].get("eventData") or {})
                    except Exception:
                        log.exception("Error handling OBS event %s", msg["d"].get("eventType"))
        finally:
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(ObsError("OBS connection closed"))
            self.pending.clear()

    async def request(self, request_type: str, data: dict | None = None, timeout: float = 10) -> dict:
        self.n += 1
        rid = str(self.n)
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self.ws.send(json.dumps({"op": 6, "d": {"requestType": request_type, "requestId": rid,
                                                      "requestData": data or {}}}))
        d = await asyncio.wait_for(fut, timeout)
        status = d["requestStatus"]
        if not status["result"]:
            raise ObsError(f"{request_type} failed: {status.get('comment') or status.get('code')}")
        return d.get("responseData") or {}

    async def close(self) -> None:
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- Twitch chat

@dataclass
class ChatMsg:
    t: float
    user: str
    name: str
    text: str
    is_mod: bool
    hype: bool = False


PRIVMSG = re.compile(r"^(?:@(?P<tags>\S+) )?:(?P<user>[^!\s]+)!\S+ PRIVMSG #\S+ :(?P<text>.*)$")


def parse_privmsg(line: str) -> ChatMsg | None:
    m = PRIVMSG.match(line)
    if not m:
        return None
    tags = dict(kv.split("=", 1) for kv in (m["tags"] or "").split(";") if "=" in kv)
    text = m["text"]
    if text.startswith("\x01ACTION ") and text.endswith("\x01"):  # /me messages
        text = text[8:-1]
    return ChatMsg(t=time.monotonic(), user=m["user"].lower(), name=tags.get("display-name") or m["user"],
                   text=text, is_mod=tags.get("mod") == "1" or "broadcaster/" in tags.get("badges", ""))


async def chat_loop(channel: str, on_message, on_status=lambda connected: None) -> None:
    """Read-only anonymous connection to Twitch chat; reconnects on its own."""
    channel = channel.lower().lstrip("#")
    while True:
        try:
            async with ws_connect("wss://irc-ws.chat.twitch.tv:443", open_timeout=10) as ws:
                await ws.send("CAP REQ :twitch.tv/tags")
                await ws.send("PASS SCHMOOPIIE")
                await ws.send(f"NICK justinfan{random.randint(10000, 99999)}")
                await ws.send(f"JOIN #{channel}")
                log.info("Reading Twitch chat for #%s.", channel)
                on_status(True)
                async for raw in ws:
                    for line in raw.split("\r\n"):
                        if not line:
                            continue
                        if line.startswith("PING"):
                            await ws.send("PONG" + line[4:])
                        elif line.startswith(":tmi.twitch.tv RECONNECT"):
                            raise ConnectionError("Twitch asked us to reconnect")
                        else:
                            msg = parse_privmsg(line)
                            if msg:
                                on_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Twitch chat disconnected (%s); retrying in 5 s.", e)
        finally:
            on_status(False)
        await asyncio.sleep(5)


# --------------------------------------------------------------------------- detectors

class ChatDetector:
    """Scores chat over a sliding window and compares it with the channel's normal rate."""

    def __init__(self, c: dict):
        self.c = c
        words = [w.lower() for w in c["hype_words"]]
        self.hype_phrases = [w for w in words if " " in w]
        self.hype_words = {w for w in words if " " not in w}
        self.ignore = {u.lower() for u in c["ignore_users"]}
        self.command = (c["clip_command"] or "").lower()
        self.window: deque[ChatMsg] = deque()
        self.history: deque[float] = deque(maxlen=int(c["baseline_seconds"]))
        self.recent: deque[ChatMsg] = deque(maxlen=200)
        self.armed = True
        self.last = None  # (score, baseline, threshold, users) for --tune
        self.reset_stats()

    def reconfigure(self) -> None:
        """Pick up changed settings (the dict self.c was updated in place) without losing the baseline."""
        c = self.c
        words = [w.lower() for w in c["hype_words"]]
        self.hype_phrases = [w for w in words if " " in w]
        self.hype_words = {w for w in words if " " not in w}
        self.ignore = {u.lower() for u in c["ignore_users"]}
        self.command = (c["clip_command"] or "").lower()
        self.history = deque(self.history, maxlen=int(c["baseline_seconds"]))

    def reset_stats(self) -> None:
        self.n_messages = 0
        self.best = None  # (score/threshold ratio, score, threshold, users) of the busiest moment

    def is_hype(self, text: str) -> bool:
        low = text.lower()
        if "hahah" in low or any(p in low for p in self.hype_phrases):
            return True
        return any(tok in self.hype_words for tok in re.findall(r"\w+|[^\w\s]", low))

    def add(self, msg: ChatMsg) -> str | None:
        """Returns a reason if this message is a clip command."""
        self.recent.append(msg)
        self.n_messages += 1
        if msg.user in self.ignore:
            return None
        first = msg.text.strip().split(maxsplit=1)[0].lower() if msg.text.strip() else ""
        if self.command and first == self.command:
            if self.c["clip_command_who"] == "everyone" or msg.is_mod:
                return f"{self.command} by {msg.name}"
            return None
        msg.hype = self.is_hype(msg.text)
        self.window.append(msg)
        return None

    def tick(self, now: float) -> str | None:
        while self.window and now - self.window[0].t > self.c["window_seconds"]:
            self.window.popleft()
        per_user: Counter = Counter()
        score = 0.0
        for m in self.window:
            per_user[m.user] += 1
            if per_user[m.user] <= self.c["max_messages_per_user"]:  # one spammer can't trigger it
                score += 1 + (self.c["hype_bonus"] if m.hype else 0)
        users = len(per_user)
        baseline = statistics.fmean(self.history) if self.history else 0.0
        threshold = max(self.c["min_score"], baseline * self.c["multiplier"])
        self.history.append(score)
        self.last = (score, baseline, threshold, users)
        if score and (self.best is None or score / threshold > self.best[0]):
            self.best = (score / threshold, score, threshold, users)
        if score >= threshold and users >= self.c["min_users"]:
            if self.armed:
                self.armed = False
                return f"chat spike: {users} chatters, score {score:.0f} (normal {baseline:.1f})"
        elif score < threshold * 0.6:
            self.armed = True
        return None

    def excerpt(self, now: float, seconds: float, lines: int) -> list[str]:
        return [f"{m.name}: {m.text}" for m in self.recent if now - m.t <= seconds][-lines:]


class AudioDetector:
    """Watches one OBS audio input for loud moments compared with your normal speaking level."""

    def __init__(self, c: dict):
        self.c = c
        self.short: deque[tuple[float, float]] = deque()
        self.history: deque[float] = deque(maxlen=int(c["baseline_seconds"]))
        self.tick_peak = -120.0
        self.tick_sum = 0.0
        self.tick_n = 0
        self.armed = True
        self.last = None  # (loud, baseline, threshold) for --tune
        self.level, self.level_t = -120.0, 0.0  # loudness right now (last half second), for a live meter
        self.seen_inputs: set[str] = set()  # OBS sources with audio, for the Settings mic list
        self.reset_stats()

    def reconfigure(self) -> None:
        self.history = deque(self.history, maxlen=int(self.c["baseline_seconds"]))

    def reset_stats(self) -> None:
        self.best = None  # (margin to threshold, loud, baseline, threshold) of the loudest moment

    @staticmethod
    def to_db(power: float) -> float:
        return 10 * math.log10(max(power, 1e-12))

    def on_meters(self, inputs: list, now: float) -> None:
        for i in inputs:
            if i.get("inputName") and len(self.seen_inputs) < 100:
                self.seen_inputs.add(i["inputName"])
            if i.get("inputName") != self.c["input"]:
                continue
            mags = [ch[0] for ch in (i.get("inputLevelsMul") or []) if ch]
            power = max(mags, default=0.0) ** 2
            self.short.append((now, power))
            while now - self.short[0][0] > 0.5:
                self.short.popleft()
            # Average the sound energy, not the decibels: a gap between words must not sink a shout.
            self.level = self.to_db(statistics.fmean(pw for _, pw in self.short))
            self.level_t = now
            self.tick_peak = max(self.tick_peak, self.level)
            self.tick_sum += power
            self.tick_n += 1

    def tick(self, now: float) -> str | None:
        if not self.tick_n:
            self.last = None
            return None
        loud, mean = self.tick_peak, self.to_db(self.tick_sum / self.tick_n)
        self.tick_peak, self.tick_sum, self.tick_n = -120.0, 0.0, 0
        baseline = statistics.median(self.history) if len(self.history) >= 5 else None
        if mean > self.c["silence_db"]:
            self.history.append(mean)  # only learn from seconds where you're talking
        threshold = self.c["min_db"] if baseline is None else max(self.c["min_db"], baseline + self.c["jump_db"])
        self.last = (loud, baseline, threshold)
        if mean > self.c["silence_db"] and (self.best is None or loud - threshold > self.best[0]):
            self.best = (loud - threshold, loud, baseline, threshold)
        if loud >= threshold:
            if self.armed:
                self.armed = False
                normal = f"{baseline:.0f} dB" if baseline is not None else "still learning"
                return f"mic spike: {loud:.0f} dB (normal {normal})"
        elif loud < threshold - 4:
            self.armed = True
        return None


# --------------------------------------------------------------------------- app

@dataclass
class Pending:
    due: float
    wall: datetime
    reasons: list[dict] = field(default_factory=list)
    timecode: str | None = None
    chat: list[str] = field(default_factory=list)
    vertical: asyncio.Future | None = None  # path of the matching vertical replay, if any
    marker: asyncio.Task | None = None  # the Twitch VOD marker for this clip, if any


def safe_filename(s: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s).strip()[:120]


class App:
    def __init__(self, cfg: dict, args):
        self.cfg, self.args = cfg, args
        self.stop = asyncio.Event()
        self.chat = ChatDetector(cfg["chat"])
        self.audio = AudioDetector(cfg["audio"])
        self.obs: Obs | None = None
        self.obs_probe: dict = {}
        self.obs_error: str | None = None  # why the last OBS connection failed, for the window
        self.streaming = False
        self.rb_active = False
        self.we_started_rb = False
        self.pending: Pending | None = None
        self.awaiting: deque[Pending] = deque()
        self.filing = 0
        self.last_save = -1e9
        self.session_clips = 0
        self.vertical_queue: deque[Pending] = deque()
        self.tasks: set[asyncio.Task] = set()
        self.status_due = time.monotonic() + 60 * self.cfg["log"]["status_minutes"]
        self.period_clips = 0
        self.period_start = time.monotonic()
        # Lawn Mower: stays running after the stream, can pause, and hears about finished streams.
        self.app_mode = False
        self.paused = False
        self.chat_connected = False
        self.clips_filed = 0  # clips filed since start, so the window knows when to refresh its list
        self.on_review_ready = lambda n: None
        self.twitch = twitch_api.Twitch(HERE / "twitch-token.dat")

    def spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    # ---- triggers and saving

    def clip_now(self) -> str | None:
        """The Clip now button. Returns why it can't clip, or None."""
        if not (self.rb_active or self.args.dry_run):
            return "The Replay Buffer is off."
        self.trigger("manual", "Clip now button", "manual", 0)
        return None

    def set_paused(self, paused: bool) -> None:
        if paused != self.paused:
            self.paused = paused
            log.info("Automatic clipping %s.", "paused" if paused else "resumed")

    def trigger(self, kind: str, detail: str, short: str, delay: float) -> None:
        if not (self.rb_active or self.args.dry_run):
            log.debug("Ignoring %s: Replay Buffer is off.", detail)
            return
        if self.paused and kind != "manual":
            log.info("Paused, so not clipping: %s", detail)
            return
        reason = {"kind": kind, "detail": detail, "short": short}
        if self.pending:
            self.pending.reasons.append(reason)
            log.info("Also: %s", detail)
            return
        now = time.monotonic()
        if kind != "manual" and now - self.last_save < self.cfg["clips"]["cooldown_seconds"]:
            log.info("Skipped (cooldown after the last clip): %s", detail)
            return
        self.pending = Pending(due=now + delay, wall=datetime.now(), reasons=[reason])
        log.info("Clip-worthy: %s (saving in %d s)", detail, delay)

    async def save_now(self) -> None:
        p, self.pending = self.pending, None
        self.last_save = time.monotonic()
        desc = "; ".join(r["detail"] for r in p.reasons)
        p.chat = self.chat.excerpt(time.monotonic(), 45, self.cfg["clips"]["chat_lines_in_journal"])
        if self.args.dry_run:
            log.info("[dry run] Would save a clip: %s", desc)
            return
        if not (self.obs and self.rb_active):
            log.warning("Wanted a clip (%s) but the Replay Buffer is off.", desc)
            return
        p.timecode = await self.stream_timecode()
        self.awaiting.append(p)
        try:
            await self.obs.request("SaveReplayBuffer")
            log.info("Saving clip: %s", desc)
            self.mark(p)
        except Exception as e:
            self.awaiting.remove(p)
            log.error("Could not save the Replay Buffer: %s", e)

    async def stream_timecode(self) -> str | None:
        try:
            st = await self.obs.request("GetStreamStatus")
            return st.get("outputTimecode") if st.get("outputActive") else None
        except Exception:
            return None

    def on_replay_saved(self, path: str) -> None:
        if self.awaiting:
            p = self.awaiting.popleft()
        else:  # saved by hand (Stream Deck, hotkey, OBS button)
            self.last_save = time.monotonic()
            p = Pending(due=0, wall=datetime.now(),
                        reasons=[{"kind": "manual", "detail": "saved by hand", "short": "manual"}],
                        chat=self.chat.excerpt(time.monotonic(), 45, self.cfg["clips"]["chat_lines_in_journal"]))
            self.mark(p)
        # The Vertical Mirror plugin saves a vertical twin of every replay and announces it.
        p.vertical = asyncio.get_running_loop().create_future()
        self.vertical_queue.append(p)
        self.filing += 1
        self.spawn(self.file_clip(Path(path), p))

    def mark(self, p: Pending) -> None:
        """Drop a Twitch marker on the live VOD for this clip (in the background)."""
        if (self.args.dry_run or not self.streaming or not self.cfg["twitch"]["markers"]
                or not self.twitch.connected or p.marker):
            return
        desc = "Lawn Mower: " + "; ".join(r["detail"] for r in p.reasons)
        p.marker = asyncio.create_task(self._create_marker(desc))
        self.tasks.add(p.marker)
        p.marker.add_done_callback(self.tasks.discard)

    async def _create_marker(self, desc: str) -> dict | None:
        try:
            m = await asyncio.to_thread(self.twitch.create_marker, desc)
        except Exception as e:
            log.warning("Could not mark the Twitch VOD: %s", e)
            return None
        pos = m.get("position")
        at = f"{pos // 3600}:{pos // 60 % 60:02d}:{pos % 60:02d}" if isinstance(pos, int) else "?"
        if m.get("vod_id"):
            log.info("Marked the Twitch VOD at %s.", at)
        else:
            log.warning("Marked the stream at %s, but couldn't find its VOD, so no Twitch clip can be made from it. "
                        "Is Store past broadcasts on?", at)
        return m

    def on_vertical_saved(self, path: str) -> None:
        while self.vertical_queue:
            p = self.vertical_queue.popleft()
            if p.vertical and not p.vertical.done():
                p.vertical.set_result(path)
                return
        log.info("Vertical replay saved with no clip to pair it with: %s", path)

    async def wait_for_vertical(self, p: Pending) -> str | None:
        try:
            try:
                r = await self.obs.request("CallVendorRequest", {"vendorName": VERTICAL_VENDOR,
                                                                 "requestType": "get_replay_status"})
                active = bool((r.get("responseData") or {}).get("active"))
            except Exception:
                active = False  # plugin missing or too old
            if not active:
                return None
            return await asyncio.wait_for(asyncio.shield(p.vertical), 20)
        except asyncio.TimeoutError:
            log.warning("The vertical replay never arrived for this clip.")
            return None
        finally:
            if p in self.vertical_queue:
                self.vertical_queue.remove(p)

    async def file_clip(self, src: Path, p: Pending) -> None:
        try:
            if p.timecode is None and p.reasons[0]["kind"] == "manual" and self.obs:
                p.timecode = await self.stream_timecode()
            folder = Path(self.cfg["clips"]["folder"]) if self.cfg["clips"]["folder"] else src.parent / "Auto Clips"
            folder.mkdir(parents=True, exist_ok=True)
            (HERE / "clip_folder.txt").write_text(str(folder), encoding="utf-8")  # for review.py
            label = "+".join(dict.fromkeys(r["short"] for r in p.reasons))
            stem = safe_filename(f"{p.wall:%Y-%m-%d %H-%M-%S} {label}")
            dest = folder / f"{stem}{src.suffix}"
            n = 2
            while dest.exists():
                dest = folder / f"{stem} ({n}){src.suffix}"
                n += 1
            for attempt in range(10):
                try:
                    await asyncio.to_thread(shutil.move, src, dest)
                    break
                except PermissionError:  # OBS may still hold the file for a moment
                    await asyncio.sleep(1)
            else:
                log.error("Could not move %s; leaving it where OBS saved it.", src)
                dest = src
            vertical_name = None
            vsrc = await self.wait_for_vertical(p) if (p.vertical and self.obs) else None
            if vsrc:
                vsrc = Path(vsrc)
                vdest = dest.with_name(f"{dest.stem} (vertical){vsrc.suffix}")
                for attempt in range(10):
                    try:
                        await asyncio.to_thread(shutil.move, vsrc, vdest)
                        vertical_name = vdest.name
                        break
                    except PermissionError:
                        await asyncio.sleep(1)
                    except FileNotFoundError:
                        break
                else:
                    log.error("Could not move the vertical clip %s.", vsrc)
            entry = {
                "time": p.wall.isoformat(timespec="seconds"),
                "file": dest.name,
                "vertical": vertical_name,
                "stream_time": p.timecode,
                "reasons": [{"kind": r["kind"], "detail": r["detail"]} for r in p.reasons],
                "chat": p.chat,
            }
            if p.marker:
                try:
                    m = await asyncio.wait_for(asyncio.shield(p.marker), 20)
                    if m:
                        entry["twitch"] = m
                except asyncio.TimeoutError:
                    log.warning("The Twitch marker took too long; this clip won't have one.")
            with (folder / "clips.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self.session_clips += 1
            self.period_clips += 1
            self.clips_filed += 1
            log.info("Clip saved: %s%s", dest, " (+ vertical)" if vertical_name else "")
        except Exception:
            log.exception("Error filing clip %s", src)
        finally:
            self.filing -= 1

    # ---- OBS

    def on_obs_event(self, event: str, d: dict) -> None:
        if event == "InputVolumeMeters":
            self.audio.on_meters(d.get("inputs", []), time.monotonic())
        elif event == "ReplayBufferSaved":
            self.on_replay_saved(d.get("savedReplayPath", ""))
        elif event == "ReplayBufferStateChanged":
            if d.get("outputState") in ("OBS_WEBSOCKET_OUTPUT_STARTED", "OBS_WEBSOCKET_OUTPUT_STOPPED"):
                self.rb_active = bool(d.get("outputActive"))
                log.info("Replay Buffer %s.", "on" if self.rb_active else "off")
        elif event == "StreamStateChanged":
            self.spawn(self.on_stream_state(d.get("outputState")))
        elif event == "VendorEvent" and d.get("vendorName") == VERTICAL_VENDOR:
            if d.get("eventType") == "replay_saved" and (d.get("eventData") or {}).get("path"):
                self.on_vertical_saved(d["eventData"]["path"])

    async def on_stream_state(self, state: str) -> None:
        if state == "OBS_WEBSOCKET_OUTPUT_STARTED":
            self.streaming = True
            log.info("Stream started.")
            await self.ensure_replay_buffer()
        elif state == "OBS_WEBSOCKET_OUTPUT_STOPPED":
            self.streaming = False
            log.info("Stream ended.")
            if self.cfg["log"]["status_minutes"]:
                self.log_status(stream_end=True)
            if self.pending:
                await self.save_now()
            for _ in range(60):  # let the last clips (and their vertical twins) land before shutting down
                if not self.awaiting and not self.filing:
                    break
                await asyncio.sleep(0.5)
            if self.we_started_rb and self.rb_active and self.cfg["clips"]["stop_replay_buffer_with_stream"]:
                try:
                    await self.obs.request("StopReplayBuffer")
                    self.we_started_rb = False
                except Exception as e:
                    log.warning("Could not stop the Replay Buffer: %s", e)
            if self.session_clips and not self.args.dry_run:
                log.info("%d clip(s) from this stream are ready to review.", self.session_clips)
                if self.cfg["clips"]["open_review_after_stream"]:
                    self.on_review_ready(self.session_clips)
            self.session_clips = 0
            if self.cfg["clips"]["exit_when_stream_ends"] and not self.app_mode:
                log.info("Exiting because the stream ended.")
                self.stop.set()

    async def ensure_replay_buffer(self) -> None:
        if self.rb_active or not self.cfg["clips"]["start_replay_buffer_with_stream"]:
            return
        try:
            await self.obs.request("StartReplayBuffer")
            self.we_started_rb = True
            self.rb_active = True
            log.info("Started the Replay Buffer.")
        except Exception as e:
            log.error("Could not start the Replay Buffer (%s). Enable it in OBS Settings > Output > Replay Buffer.", e)

    async def probe_obs(self) -> dict:
        """What Lawn Mower's setup checklist needs to know about OBS: is the Replay Buffer turned on
        in OBS's settings, how long it is, and which sources there are (for the mic)."""
        obs, out = self.obs, {}
        if not obs:
            return out
        try:
            await obs.request("GetReplayBufferStatus")
            out["rb"] = True
        except ObsError:
            out["rb"] = False
        try:
            mode = (await obs.request("GetProfileParameter", {"parameterCategory": "Output",
                                                              "parameterName": "Mode"})).get("parameterValue")
            cat = "AdvOut" if mode == "Advanced" else "SimpleOutput"
            out["rb_seconds"] = int((await obs.request("GetProfileParameter", {"parameterCategory": cat,
                                                                               "parameterName": "RecRBTime"})).get("parameterValue") or 0)
        except Exception:
            pass
        try:
            out["inputs"] = sorted(i["inputName"] for i in (await obs.request("GetInputList")).get("inputs", []))
        except Exception:
            pass
        self.obs_probe = out
        return out

    async def on_obs_connected(self) -> None:
        obs = self.obs
        self.streaming = bool((await obs.request("GetStreamStatus")).get("outputActive"))
        try:
            self.rb_active = bool((await obs.request("GetReplayBufferStatus")).get("outputActive"))
        except ObsError as e:
            log.error("Replay Buffer unavailable (%s). Enable it in OBS Settings > Output > Replay Buffer.", e)
        try:
            mode = (await obs.request("GetProfileParameter", {"parameterCategory": "Output",
                                                              "parameterName": "Mode"})).get("parameterValue")
            cat = "AdvOut" if mode == "Advanced" else "SimpleOutput"
            secs = int((await obs.request("GetProfileParameter", {"parameterCategory": cat,
                                                                  "parameterName": "RecRBTime"})).get("parameterValue") or 0)
            longest = max(self.cfg["chat"]["save_delay_seconds"], self.cfg["audio"]["save_delay_seconds"])
            if secs < 45:
                log.warning("The Replay Buffer keeps only %d s. Chat reacts 5-15 s after a moment, so 60-90 s "
                            "is recommended (OBS Settings > Output > Replay Buffer).", secs)
            if secs and longest >= secs - 10:
                log.warning("A save delay of %d s leaves little of the %d s buffer before the moment.", longest, secs)
        except Exception as e:
            log.debug("Could not read Replay Buffer length: %s", e)
        if self.cfg["audio"]["enabled"]:
            names = {i["inputName"] for i in (await obs.request("GetInputList")).get("inputs", [])}
            if self.cfg["audio"]["input"] not in names:
                log.warning("OBS has no audio input named '%s'. Inputs: %s", self.cfg["audio"]["input"],
                            ", ".join(sorted(names)))
        log.info("Stream is %s; Replay Buffer is %s.", "live" if self.streaming else "offline",
                 "on" if self.rb_active else "off")
        try:
            await self.probe_obs()
        except Exception as e:
            log.debug("Setup check of OBS failed: %s", e)
        if self.streaming:
            await self.ensure_replay_buffer()

    async def obs_loop(self) -> None:
        subs = EV_OUTPUTS | EV_VENDORS | EV_INPUT_VOLUME_METERS  # meters also feed the Settings mic list
        self.obs_retry = asyncio.Event()  # set when the OBS address or password changes
        waiting_logged = None
        while not self.stop.is_set():
            self.obs_conn = (self.cfg["obs"]["url"], self.cfg["obs"]["password"])
            obs = Obs(*self.obs_conn, self.on_obs_event)
            try:
                await obs.connect(subs)
            except Exception as e:
                await obs.close()
                self.obs_error = obs_problem(e)
                if waiting_logged != self.obs_error:
                    log.warning("Waiting for OBS: %s", self.obs_error)
                    waiting_logged = self.obs_error
                self.obs_retry.clear()
                try:
                    await asyncio.wait_for(self.obs_retry.wait(), 5)
                except asyncio.TimeoutError:
                    pass
                continue
            waiting_logged, self.obs_error = None, None
            self.obs = obs
            log.info("Connected to OBS.")
            reader = asyncio.create_task(obs.run())
            try:
                await self.on_obs_connected()
                await reader
                log.warning("OBS closed the connection.")
            except Exception as e:
                log.warning("OBS connection lost: %s", e)
            finally:
                reader.cancel()
                self.obs, self.rb_active, self.obs_probe = None, False, {}
                await obs.close()
            await asyncio.sleep(2)

    # ---- main loop

    def set_chat_status(self, connected: bool) -> None:
        self.chat_connected = connected

    def on_chat(self, msg: ChatMsg) -> None:
        reason = self.chat.add(msg)
        if reason:
            self.trigger("command", reason, f"clip by {msg.name}", self.cfg["chat"]["save_delay_seconds"])

    async def tick_loop(self) -> None:
        while not self.stop.is_set():
            await asyncio.sleep(1)
            now = time.monotonic()
            if self.cfg["chat"]["enabled"] and (r := self.chat.tick(now)):
                self.trigger("chat", r, "chat", self.cfg["chat"]["save_delay_seconds"])
            if self.cfg["audio"]["enabled"] and (r := self.audio.tick(now)):
                self.trigger("mic", r, "mic", self.cfg["audio"]["save_delay_seconds"])
            if self.pending and now >= self.pending.due:
                await self.save_now()
            if self.args.tune:
                self.print_tune()
            if self.cfg["log"]["status_minutes"] and now >= self.status_due:
                if self.streaming:
                    self.log_status()
                else:
                    self.reset_status()

    def reset_status(self) -> None:
        self.chat.reset_stats()
        self.audio.reset_stats()
        self.period_clips = 0
        self.period_start = time.monotonic()
        self.status_due = time.monotonic() + 60 * self.cfg["log"]["status_minutes"]

    def log_status(self, stream_end: bool = False) -> None:
        """One line per period saying how close each detector came, so thresholds can be tuned from the log."""
        minutes = round((time.monotonic() - self.period_start) / 60)
        parts = [f"Last {minutes} min: {self.period_clips} clip(s)"]
        if self.cfg["chat"]["enabled"]:
            b = self.chat.best
            busiest = (f"busiest 10 s scored {b[1]:.0f} (needed {b[2]:.0f}) from {b[3]} chatter(s), "
                       f"needs {self.cfg['chat']['min_users']}") if b else "no scoring messages"
            parts.append(f"chat {self.chat.n_messages} messages, {busiest}")
        if self.cfg["audio"]["enabled"]:
            b = self.audio.best
            if b:
                normal = f"{b[2]:.0f} dB" if b[2] is not None else "still learning"
                parts.append(f"mic loudest {b[1]:.0f} dB (normal {normal}, needed {b[3]:.0f} dB)")
            else:
                parts.append("mic heard no talking")
        log.info("; ".join(parts) + ".")
        cb, ab = self.chat.best, self.audio.best
        record = {
            "time": datetime.now().isoformat(timespec="seconds"), "minutes": minutes, "clips": self.period_clips,
            "chat_messages": self.chat.n_messages,
            "chat_best": {"score": cb[1], "needed": cb[2], "chatters": cb[3]} if cb else None,
            "mic_best": {"loud": round(ab[1], 1), "normal": None if ab[2] is None else round(ab[2], 1),
                         "needed": round(ab[3], 1)} if ab else None,
        }
        if stream_end:
            record["stream_end"] = True
        try:
            with (HERE / "history.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError as e:
            log.debug("Could not write history.jsonl: %s", e)
        self.reset_status()

    def print_tune(self) -> None:
        parts = []
        if self.chat.last:
            s, b, t, u = self.chat.last
            parts.append(f"chat score {s:4.0f} (normal {b:4.1f}, needs {t:4.1f}) chatters {u:2d}")
        if self.audio.last:
            loud, b, t = self.audio.last
            base = f"{b:5.0f}" if b is not None else "  ..."
            parts.append(f"mic {loud:5.0f} dB (normal {base}, needs {t:4.0f})")
        elif self.cfg["audio"]["enabled"]:
            parts.append("mic: no meter data")
        rb = "RB on" if self.rb_active else "RB off"
        print(f"  {datetime.now():%H:%M:%S}  {rb} | " + " | ".join(parts), flush=True)

    async def run(self) -> None:
        workers = [asyncio.create_task(self.obs_loop()), asyncio.create_task(self.tick_loop())]
        self.start_chat()
        await self.stop.wait()
        self.stop_chat()
        for t in workers + list(self.tasks):
            t.cancel()
        await asyncio.gather(*workers, *self.tasks, return_exceptions=True)

    def start_chat(self) -> None:
        channel = self.cfg["twitch"]["channel"]
        self.chat_channel = channel if self.cfg["chat"]["enabled"] else None
        if not self.cfg["chat"]["enabled"]:
            return
        if channel:
            self.chat_task = asyncio.create_task(chat_loop(channel, self.on_chat, self.set_chat_status))
        else:
            log.warning("No [twitch] channel set; chat detection is off.")

    def stop_chat(self) -> None:
        t = getattr(self, "chat_task", None)
        if t:
            t.cancel()
            self.chat_task = None
        self.chat_connected = False

    def apply_settings(self) -> None:
        """After Settings changed self.cfg in place: update what was worked out from it."""
        if (self.cfg["obs"]["url"], self.cfg["obs"]["password"]) != getattr(self, "obs_conn", None):
            log.info("OBS connection details changed; connecting again.")
            if self.obs and self.obs.ws:
                asyncio.ensure_future(self.obs.ws.close())  # obs_loop reconnects with the new ones
            if getattr(self, "obs_retry", None):
                self.obs_retry.set()
        self.chat.reconfigure()
        self.audio.reconfigure()
        wanted = self.cfg["twitch"]["channel"] if self.cfg["chat"]["enabled"] else None
        if wanted != getattr(self, "chat_channel", None):
            self.stop_chat()
            self.start_chat()
        log.info("Settings saved.")


def main() -> int:
    ap = argparse.ArgumentParser(description="Save OBS Replay Buffer clips when chat or your mic spikes.")
    ap.add_argument("--config", type=Path, default=HERE / "config.toml")
    ap.add_argument("--tune", action="store_true", help="print live chat/mic numbers every second")
    ap.add_argument("--dry-run", action="store_true", help="detect and log, but never save clips")
    args = ap.parse_args()

    setup_logging(verbose=args.tune)
    cfg = load_config(args.config)

    # Only one copy at a time (the Stream Deck button might be pressed twice).
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", 47811))
    except OSError:
        log.info("Auto Clipper is already running.")
        return 0

    log.info("Auto Clipper starting%s.", " (dry run)" if args.dry_run else "")
    try:
        asyncio.run(App(cfg, args).run())
    except KeyboardInterrupt:
        pass
    log.info("Auto Clipper stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
