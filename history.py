"""History for Lawn Mower: groups the snapshots in history.jsonl (written while live) into
streams, and turns how close chat and the mic came to a clip into tuning tips.

Copyright (c) 2026 GryphonHeart LLC. All rights reserved.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path


def load(path: Path) -> list[dict]:
    out = []
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    r["_t"] = datetime.fromisoformat(r["time"])
                    out.append(r)
                except (ValueError, KeyError):
                    continue
    except FileNotFoundError:
        pass
    out.sort(key=lambda r: r["_t"])
    return out


def streams(path: Path, cfg: dict) -> list[dict]:
    """Newest first. A stream ends at a stream_end snapshot, or at a long gap between snapshots."""
    groups: list[list[dict]] = []
    for r in load(path):
        prev = groups[-1][-1] if groups else None
        gap = timedelta(minutes=max(30, 2 * (r.get("minutes") or 15) + 10))
        if prev is None or prev.get("stream_end") or r["_t"] - prev["_t"] > gap:
            groups.append([])
        groups[-1].append(r)
    out = []
    for g in groups:
        minutes = sum(r.get("minutes") or 0 for r in g)
        start = g[0]["_t"] - timedelta(minutes=g[0].get("minutes") or 0)
        points = [{k: v for k, v in r.items() if k != "_t"} for r in g]
        out.append({
            "id": g[0]["time"], "start": start.isoformat(timespec="seconds"), "end": g[-1]["time"],
            "minutes": minutes, "clips": sum(r.get("clips") or 0 for r in g),
            "chat_messages": sum(r.get("chat_messages") or 0 for r in g),
            "points": points, "tips": tips(g, minutes, cfg),
        })
    out.reverse()
    return out


def tips(g: list[dict], minutes: int, cfg: dict) -> list[dict]:
    """Plain-language tuning suggestions, each pointing at the setting to change."""
    out = []
    chat, audio = cfg.get("chat", {}), cfg.get("audio", {})
    clips = sum(r.get("clips") or 0 for r in g)
    hours = max(minutes / 60, 0.25)

    cb = [r["chat_best"] for r in g if r.get("chat_best")]
    messages = sum(r.get("chat_messages") or 0 for r in g)
    if chat.get("enabled", True) and messages:
        need_users = chat.get("min_users", 3)
        most_users = max((c["chatters"] for c in cb), default=0)
        best = max(cb, key=lambda c: c["score"] / max(c["needed"], 1), default=None)
        if most_users and most_users < need_users:
            out.append({"field": "chat.min_users", "kind": "chat",
                        "text": f"Chat never had {need_users} different people chatting within "
                                f"{chat.get('window_seconds', 10)} seconds; the most was {most_users}. "
                                f"Set Chatters needed to {most_users} so your chat's busy moments can count."})
        elif best and best["score"] < best["needed"]:
            ratio = best["score"] / max(best["needed"], 1)
            if ratio >= 0.6:
                out.append({"field": "chat.min_score", "kind": "chat",
                            "text": f"Chat's busiest moment scored {best['score']:g}, close to the {best['needed']:g} "
                                    f"needed. Lowering Activity score needed a little would have caught it."})

    mb = [r["mic_best"] for r in g if r.get("mic_best")]
    if audio.get("enabled", True) and mb:
        best = max(mb, key=lambda m: m["loud"] - m["needed"])
        short = best["needed"] - best["loud"]
        if short > 0:
            out.append({"field": "audio.jump_db", "kind": "mic",
                        "text": f"Your loudest moment was {best['loud']:.0f} dB, {short:.0f} dB under the clip line "
                                f"({best['needed']:.0f} dB). If that moment was clip-worthy, lower How much louder "
                                f"by about {short + 1:.0f} dB."})
    elif audio.get("enabled", True) and minutes >= 30:
        out.append({"field": "audio.input", "kind": "mic",
                    "text": "The mic heard no talking all stream. Check that Mic source matches your mic's name in OBS."})

    if clips / hours > 12:
        out.append({"field": "clips.cooldown_seconds", "kind": "clips",
                    "text": f"{clips} clips in {minutes // 60} h {minutes % 60} min is a lot to review. Raise the "
                            f"thresholds a little, or the time between automatic clips."})
    return out
