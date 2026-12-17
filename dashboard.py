from __future__ import annotations

import time

from astrbot.api.platform import MessageType
from astrbot.api.web import error_response, json_response, request
from astrbot.core.platform.message_session import MessageSession

DEFAULTS = {
    "enabled": True,
    "chat_tools": True,
    "chime_in": True,
    "idle_enabled": True,
    "idle_targets": [],
    "idle_wait_minutes": 30,
    "lifetime_minutes": 25,
    "provider_id": "",
    "idle_provider_id": "",
    "interop_enabled": True,
}


class Dashboard:
    def __init__(self, plugin, context, name):
        self.plugin = plugin
        self.context = context
        self.config = plugin.config
        context.register_web_api(f"/{name}/state", self.state, ["GET"], "分身小屋")
        context.register_web_api(
            f"/{name}/settings", self.save, ["POST"], "保存分身设置"
        )
        context.register_web_api(f"/{name}/dismiss", self.dismiss, ["POST"], "送别分身")

    def denied(self):
        dashboard = self.context.get_config().get("dashboard", {})
        return request.username != dashboard.get("username", "astrbot")

    async def state(self):
        if self.denied():
            return error_response("需要 AstrBot 管理权限。", status_code=403)
        settings = {
            key: self.config.get(key, default) for key, default in DEFAULTS.items()
        }
        settings["idle_wait_minutes"] = int(self.plugin.delay() / 60)
        settings["idle_targets"] = list(self.plugin.idle_targets().values())
        now = time.monotonic()
        active = []
        for key in list(self.plugin.personas):
            persona = self.plugin.active(key)
            if persona:
                active.append(
                    {
                        "id": persona.id,
                        "name": persona.name,
                        "portrait": persona.portrait,
                        "origin": persona.origin,
                        "seconds": max(0, round(persona.expires_at - now)),
                    }
                )
        providers = []
        for provider in self.context.get_all_providers():
            meta = provider.meta()
            providers.append({"id": meta.id, "model": meta.model})
        return json_response(
            {
                "settings": settings,
                "active": active,
                "providers": providers,
                "links": self.plugin.companions.status(),
            }
        )

    async def save(self):
        if self.denied():
            return error_response("需要 AstrBot 管理权限。", status_code=403)
        data = await request.json(default={})
        if not isinstance(data, dict):
            return error_response("无法读取设置。")
        changes = {}
        for key, default in DEFAULTS.items():
            if key not in data:
                continue
            value = data[key]
            if type(value) is not type(default) or (
                type(default) is int and value <= 0
            ):
                return error_response("请填写有效的设置。")
            changes[key] = value.strip() if isinstance(value, str) else value
        if "idle_targets" in changes:
            targets = []
            for item in changes["idle_targets"]:
                try:
                    origin = item.strip()
                    session = MessageSession.from_str(origin)
                    if (
                        session.message_type
                        not in {MessageType.GROUP_MESSAGE, MessageType.FRIEND_MESSAGE}
                        or not session.session_id
                        or not session.platform_id
                    ):
                        raise ValueError
                except (AttributeError, ValueError):
                    return error_response("会话 UMO 无效，请从目标会话使用 /sid 复制。")
                targets.append(origin)
            changes["idle_targets"] = list(dict.fromkeys(targets))
        old_delay = self.plugin.delay()
        await self.config.save_config_async(changes)
        if self.plugin.delay() != old_delay:
            self.plugin.due.clear()
        if not self.plugin.enabled():
            for key in self.plugin.personas.keys() | self.plugin.jobs.keys():
                self.plugin.dismiss(key)
        return json_response({"saved": True})

    async def dismiss(self):
        if self.denied():
            return error_response("需要 AstrBot 管理权限。", status_code=403)
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("无法读取分身编号。")
        wanted = payload.get("id")
        for key in list(self.plugin.personas):
            persona = self.plugin.active(key)
            if persona and persona.id == wanted:
                self.plugin.dismiss(key)
                break
        return json_response({"dismissed": True})
