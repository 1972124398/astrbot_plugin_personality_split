from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from .personas import clean_text

LINKS = {
    "short_term_mood": "短期共享情绪",
    "play_together": "陪它玩",
    "self_amusement": "自娱自乐",
    "daily_routine": "日常调查",
}


@dataclass
class IdleLease:
    link: Any = None
    token: str = ""


class Companions:
    """Discover optional companions through their installed AstrBot instances."""

    def __init__(self, context, config):
        self.context = context
        self.config = config
        self.owner = uuid4().hex

    def peer(self, role: str, origin: str = ""):
        if not self.config.get("interop_enabled", True):
            return None
        name = f"astrbot_plugin_{role}"
        try:
            star = self.context.get_registered_star(name)
            if not star or not star.activated or not star.star_cls:
                return None
            peer = star.star_cls
            config = getattr(peer, "config", None) or {}
            if origin:
                allowed = self.context.get_config(umo=origin).get("plugin_set", ["*"])
                if not any(item in allowed for item in ("*", name, star.plugin_id)):
                    return None
            if (
                getattr(peer, "closing", False)
                or not config.get("enabled", True)
                or not config.get("interop_enabled", True)
            ):
                return None
            return peer
        except Exception:
            return None

    def status(self) -> dict[str, bool]:
        return {name: bool(self.peer(role)) for role, name in LINKS.items()}

    def snapshot(self, role: str, origin: str) -> dict:
        read = getattr(self.peer(role, origin), "companion_snapshot", None)
        if read:
            try:
                result = read(origin)
                if isinstance(result, dict):
                    return result
            except Exception:
                pass
        return {}

    def mood(self, origin: str) -> dict:
        snapshot = self.snapshot("short_term_mood", origin)
        mood = clean_text(snapshot.get("ambient_emotion"), 200)
        return {"本体的当前心情": mood} if mood else {}

    def playing(self, origin: str) -> bool:
        game = self.snapshot("play_together", origin).get("current_game") or {}
        return game.get("phase") in {"invite", "playing", "ending"}

    def allows_idle(self, origin: str) -> bool:
        if self.playing(origin) or self.snapshot("self_amusement", origin).get(
            "wants_space"
        ):
            return False
        routine = self.peer("daily_routine", origin)
        if routine:
            try:
                timing = routine.companion_timing(origin)
                return routine.timing_choice(
                    origin,
                    "personality_split",
                    timing.get("initiative_factor", 1.0),
                )
            except Exception:
                pass
        return True

    def claim(self, origin: str) -> IdleLease | None:
        if not self.allows_idle(origin):
            return None
        for role in ("self_amusement", "play_together"):
            peer = self.peer(role, origin)
            shared = getattr(peer, "link", None)
            if not shared:
                continue
            try:
                link = copy(shared)
                link.role = "personality_split"
                link.owner = self.owner
                token = link.claim_idle()
                return IdleLease(link, token) if token else None
            except (AttributeError, KeyError, TypeError):
                continue
        return IdleLease()

    @staticmethod
    def current(lease: IdleLease) -> bool:
        return not lease.link or lease.link.idle_current(lease.token)

    @staticmethod
    def sent(lease: IdleLease, origin: str, line: str) -> None:
        if lease.link:
            lease.link.sent(origin, line, kind="personality_split")

    @staticmethod
    def release(lease: IdleLease) -> None:
        if lease.link:
            lease.link.release_idle(lease.token)
