"""Twitch for Lawn Mower: sign-in, VOD markers and clips made from the VOD.

Sign-in uses Twitch's device code flow (you approve a code on twitch.tv), so the app needs
no secret. The token is stored encrypted for your Windows account (DPAPI) in
twitch-token.dat and refreshed by itself.

Copyright (c) 2026 GryphonHeart LLC. All rights reserved.
"""
from __future__ import annotations

import ctypes
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from ctypes import wintypes
from pathlib import Path

log = logging.getLogger("autoclipper")

# The Twitch application Lawn Mower signs in as: "Lawn Mower" by GryphonHeart LLC
# (dev.twitch.tv/console, Client Type: Public). Public clients carry no secret.
CLIENT_ID = "b2xctyunnrxsp33gol32vhb4z291d4"
SCOPES = "channel:manage:broadcast channel:manage:clips"  # markers; clips from the VOD


class TwitchError(Exception):
    pass


# --------------------------------------------------------------------------- DPAPI

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _crypt(data: bytes, protect: bool) -> bytes:
    src = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):  # 0x1: no UI
        raise OSError("Windows could not " + ("protect" if protect else "read") + " the Twitch token.")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


# --------------------------------------------------------------------------- HTTP

def _request(method: str, url: str, *, headers: dict | None = None, form: dict | None = None,
             body: dict | None = None, timeout: float = 15) -> tuple[int, dict]:
    data, hdrs = None, dict(headers or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except json.JSONDecodeError:
            return e.code, {}


def _message(code: int, j: dict) -> str:
    return j.get("message") or j.get("error") or f"HTTP {code}"


# --------------------------------------------------------------------------- client

class Twitch:
    def __init__(self, token_file: Path):
        self.token_file = token_file
        self.client_id = CLIENT_ID
        self.lock = threading.RLock()
        self.token: dict | None = None  # access_token, refresh_token, user_id, login, scopes
        self.device: dict | None = None  # sign-in in progress
        self.device_error: str | None = None
        self._vod_cache: tuple[str, str] | None = None  # (stream id, VOD id) of the current stream
        self._load()

    # ---- token storage

    def _load(self) -> None:
        try:
            self.token = json.loads(_crypt(self.token_file.read_bytes(), protect=False))
            if self.token.get("client_id") != self.client_id:  # signed in to an older app
                log.info("Lawn Mower has its own Twitch app now; connect Twitch again in Settings.")
                self.token = None
                self._save()
        except FileNotFoundError:
            self.token = None
        except Exception as e:
            log.warning("Could not read the saved Twitch sign-in (%s); connect Twitch again in Settings.", e)
            self.token = None

    def _save(self) -> None:
        if self.token is None:
            self.token_file.unlink(missing_ok=True)
            return
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_bytes(_crypt(json.dumps(self.token).encode(), protect=True))
        tmp.replace(self.token_file)

    # ---- status

    def status(self) -> dict:
        with self.lock:
            out = {"connected": bool(self.token), "login": (self.token or {}).get("login"),
                   "error": self.device_error}
            if self.device:
                out["device"] = {"code": self.device["user_code"], "url": self.device["verification_uri"]}
            return out

    @property
    def connected(self) -> bool:
        return bool(self.token)

    # ---- device code sign-in

    def start_sign_in(self) -> dict:
        code, j = _request("POST", "https://id.twitch.tv/oauth2/device",
                           form={"client_id": self.client_id, "scopes": SCOPES})
        if code != 200:
            raise TwitchError(f"Twitch wouldn't start the sign-in: {_message(code, j)}")
        with self.lock:
            self.device = {**j, "expires": time.monotonic() + j.get("expires_in", 1800)}
            self.device_error = None
        threading.Thread(target=self._poll_sign_in, args=(self.device,), name="twitch-sign-in", daemon=True).start()
        return {"code": j["user_code"], "url": j["verification_uri"]}

    def cancel_sign_in(self) -> None:
        with self.lock:
            self.device = None

    def _poll_sign_in(self, dev: dict) -> None:
        interval = max(dev.get("interval", 5), 2)
        while time.monotonic() < dev["expires"]:
            time.sleep(interval)
            with self.lock:
                if self.device is not dev:
                    return  # cancelled or restarted
            code, j = _request("POST", "https://id.twitch.tv/oauth2/token", form={
                "client_id": self.client_id, "scopes": SCOPES, "device_code": dev["device_code"],
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
            if code == 200:
                try:
                    self._accept(j)
                    log.info("Connected to Twitch as %s.", self.token["login"])
                except TwitchError as e:
                    with self.lock:
                        self.device_error = str(e)
                with self.lock:
                    self.device = None
                return
            msg = j.get("message", "")
            if msg == "authorization_pending":
                continue
            if msg == "slow_down":
                interval += 2
                continue
            with self.lock:
                self.device, self.device_error = None, f"Sign-in stopped: {msg or code}."
            return
        with self.lock:
            if self.device is dev:
                self.device, self.device_error = None, "The sign-in code expired. Try again."

    def _accept(self, j: dict) -> None:
        code, v = _request("GET", "https://id.twitch.tv/oauth2/validate",
                           headers={"Authorization": f"OAuth {j['access_token']}"})
        if code != 200:
            raise TwitchError("Twitch didn't accept the new sign-in.")
        with self.lock:
            self.token = {"access_token": j["access_token"], "refresh_token": j.get("refresh_token"),
                          "user_id": v["user_id"], "login": v["login"], "scopes": v.get("scopes", []),
                          "client_id": self.client_id}
            self._save()

    def disconnect(self) -> None:
        with self.lock:
            tok, self.token = self.token, None
            self._save()
        if tok:
            _request("POST", "https://id.twitch.tv/oauth2/revoke",
                     form={"client_id": self.client_id, "token": tok["access_token"]})
        log.info("Disconnected from Twitch.")

    def _refresh(self) -> None:
        with self.lock:
            tok = self.token
            if not tok or not tok.get("refresh_token"):
                raise TwitchError("Not connected to Twitch.")
            code, j = _request("POST", "https://id.twitch.tv/oauth2/token", form={
                "client_id": self.client_id, "grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
            if code != 200:
                self.token = None
                self._save()
                raise TwitchError("The Twitch sign-in expired; connect Twitch again in Settings.")
            tok["access_token"] = j["access_token"]
            tok["refresh_token"] = j.get("refresh_token", tok["refresh_token"])
            self._save()

    # ---- Helix

    def helix(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        url = "https://api.twitch.tv/helix/" + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in (1, 2):
            with self.lock:
                if not self.token:
                    raise TwitchError("Not connected to Twitch.")
                headers = {"Client-Id": self.client_id, "Authorization": f"Bearer {self.token['access_token']}"}
            code, j = _request(method, url, headers=headers, body=body)
            if code == 401 and attempt == 1:
                self._refresh()
                continue
            if code >= 400:
                raise TwitchError(_message(code, j))
            return j
        raise TwitchError("Twitch refused the request.")

    @property
    def user_id(self) -> str:
        with self.lock:
            if not self.token:
                raise TwitchError("Not connected to Twitch.")
            return self.token["user_id"]

    # ---- markers and clips

    def current_vod(self) -> tuple[str, str] | None:
        """(stream id, VOD id) of the live stream, or None if offline or VODs are off."""
        s = self.helix("GET", "streams", {"user_id": self.user_id}).get("data") or []
        if not s:
            return None
        stream_id = s[0]["id"]
        if self._vod_cache and self._vod_cache[0] == stream_id:
            return self._vod_cache
        for v in self.helix("GET", "videos", {"user_id": self.user_id, "type": "archive", "first": 5}).get("data") or []:
            if v.get("stream_id") == stream_id:
                self._vod_cache = (stream_id, v["id"])
                return self._vod_cache
        return None

    def create_marker(self, description: str) -> dict:
        """Marks the live VOD. Returns {marker_id, position, vod_id, stream_id}."""
        j = self.helix("POST", "streams/markers", body={"user_id": self.user_id, "description": description[:140]})
        m = (j.get("data") or [{}])[0]
        vod = None
        try:
            vod = self.current_vod()
        except TwitchError as e:
            log.debug("Could not look up the VOD: %s", e)
        return {"marker_id": m.get("id"), "position": m.get("position_seconds"),
                "stream_id": vod[0] if vod else None, "vod_id": vod[1] if vod else None}

    def clip_from_vod(self, vod_id: str, end_seconds: int, duration: float, title: str) -> dict:
        """Makes a public Twitch clip of the VOD ending at end_seconds. Returns {id, url, edit_url}."""
        duration = max(5.0, min(60.0, float(duration)))
        end_seconds = max(int(end_seconds), int(duration + 0.999))
        j = self.helix("POST", "videos/clips", {
            "broadcaster_id": self.user_id, "editor_id": self.user_id, "vod_id": vod_id,
            "vod_offset": end_seconds, "duration": f"{duration:.1f}", "title": title[:100] or "Clip"})
        c = (j.get("data") or [{}])[0]
        clip_id = c.get("id")
        if not clip_id:
            raise TwitchError("Twitch didn't return a clip.")
        url = None
        for _ in range(15):  # clips are made in the background; Twitch says to give up after 60 s
            time.sleep(4)
            got = self.helix("GET", "clips", {"id": clip_id}).get("data") or []
            if got:
                url = got[0].get("url")
                break
        if not url:
            raise TwitchError("Twitch didn't finish making the clip. It may still show up on your channel.")
        return {"id": clip_id, "url": url, "edit_url": c.get("edit_url")}
