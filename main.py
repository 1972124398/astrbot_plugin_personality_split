from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import unquote

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, ResultContentType, filter
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, Star
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.star.session_plugin_manager import SessionPluginManager

from .companions import Companions
from .dashboard import Dashboard
from .personas import (
    DESIGN,
    FIRST_LINE,
    IDLE_PLAN,
    MAIN_OPTIONAL,
    OPTIONAL,
    SPEAK,
    Persona,
    clean_text,
    dialogue_text,
    object_reply,
)

PLUGIN = "astrbot_plugin_personality_split"
TYPES = {MessageType.FRIEND_MESSAGE, MessageType.GROUP_MESSAGE}
Send = Callable[[str], Awaitable[None]]


def scope(origin: str) -> str:
    platform, kind, session = origin.split(":", 2)
    # WeChat Native can route a group reply through an individual member.
    if kind == MessageType.GROUP_MESSAGE.value:
        parts = session.split("|")
        if len(parts) in (3, 4) and parts[1] == "group":
            session = unquote(parts[2])
    return f"{platform}:{kind}:{session}"


def human_event(event: AstrMessageEvent) -> bool:
    envelope = event.get_extra("w1_event")
    notice = event.get_extra("w1_notice_disposition")
    message_id = str(getattr(event.message_obj, "message_id", ""))
    return (
        event.get_message_type() in TYPES
        and event.get_sender_id() != event.get_self_id()
        and not any(
            event.get_extra(key)
            for key in ("codex_bridge", "self_amusement", "play_together")
        )
        and not (
            isinstance(envelope, dict) and envelope.get("is_user_message") is False
        )
        and not (isinstance(notice, dict) and notice.get("action") == "ignore")
        and not message_id.startswith(("codex-job:", "codex-report:", "proactive:"))
    )


@dataclass
class Job:
    task: asyncio.Task[str]
    idle: bool


class PersonalitySplit(Star):
    """Create short-lived, independently contextualized companion personas."""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.companions = Companions(context, config)
        self.personas: dict[str, Persona] = {}
        self.jobs: dict[str, Job] = {}
        self.due: dict[str, float] = {}
        self.idle_worker: asyncio.Task | None = None
        self.closing = False
        Dashboard(self, context, PLUGIN)

    def enabled(self) -> bool:
        return not self.closing and self.config.get("enabled", True)

    def minutes(self, key, default):
        value = self.config.get(key, default)
        return value if type(value) is int and value > 0 else default

    def active(self, key: str) -> Persona | None:
        persona = self.personas.get(key)
        if persona and persona.expires_at <= time.monotonic():
            self.personas.pop(key)
            return None
        return persona

    async def model(
        self,
        origin,
        system,
        prompt,
        history=None,
        provider_key: str | None = "provider_id",
    ) -> str:
        provider = (
            str(self.config.get(provider_key, "") or "").strip() if provider_key else ""
        )
        async with asyncio.timeout(45):
            if not provider:
                provider = await self.context.get_current_chat_provider_id(origin)
            response = await self.context.llm_generate(
                chat_provider_id=provider,
                system_prompt=system,
                prompt=prompt,
                contexts=[message.copy() for message in (history or ())],
            )
        return clean_text(response.completion_text, 8000)

    async def main_persona(self, origin: str) -> str:
        session = MessageSession.from_str(origin)
        platform = self.context.get_platform_inst(session.platform_id)
        manager = self.context.conversation_manager
        cid = await manager.get_curr_conversation_id(origin)
        conversation = await manager.get_conversation(origin, cid) if cid else None
        (
            _,
            persona,
            _,
            special,
        ) = await self.context.persona_manager.resolve_selected_persona(
            umo=origin,
            platform_name=platform.meta().name if platform else "",
            conversation_persona_id=getattr(conversation, "persona_id", None),
            provider_settings=self.context.get_config(umo=origin).get(
                "provider_settings", {}
            ),
        )
        if special:
            try:
                from astrbot.core.astr_agent_runtime.main_agent.persona import (
                    CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT,
                )
            except ModuleNotFoundError:
                from astrbot.core.astr_main_agent_resources import (
                    CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT,
                )

            return CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT
        return clean_text(persona.get("prompt"), 3000) if persona else ""

    def create_persona(self, origin: str, details: dict) -> Persona:
        deadline = time.monotonic() + 60 * self.minutes("lifetime_minutes", 25)
        persona = Persona.written_by_main(details, deadline)
        persona.origin = origin
        return persona

    async def design(
        self, origin: str, brief: str, previous: Persona | None = None
    ) -> Persona:
        base = await self.main_persona(origin)
        request = {"召唤需求": brief or "自由发挥，找个让我有点意外的搭档。"}
        if previous:
            request["刚离场的角色"] = previous.name
            request["换人"] = "另取一个名字，给新角色一个不同的看事角度和说话口吻。"
        raw = await self.model(
            origin,
            f"{base}\n{DESIGN}",
            json.dumps(request, ensure_ascii=False),
            provider_key=None,
        )
        return self.create_persona(origin, object_reply(raw))

    async def reply(
        self, origin: str, persona: Persona, source: str, text: str, *, first=False
    ) -> tuple[str, str]:
        prompt = {"发言者": source, "发言": text}
        if persona.heard:
            prompt["最近聊天"] = (
                list(persona.heard)[:-1]
                if persona.heard[-1]["发言"] == text
                else list(persona.heard)
            )
        turn = json.dumps(prompt, ensure_ascii=False)
        reply = await self.model(
            origin,
            f"{SPEAK}\n你的名字是{persona.name}。\n{persona.prompt}"
            + (f"\n{FIRST_LINE}" if first else ""),
            turn,
            persona.history,
        )
        spoken = dialogue_text(reply, 420)
        if not spoken:
            raise ValueError("The companion did not produce a reply")
        return turn, spoken

    async def publish(
        self, key: str, persona: Persona, turn: str, spoken: str, send: Send
    ):
        if not self.enabled() or self.active(key) is not persona:
            raise ValueError("The companion has expired")
        await send(persona.label(spoken))
        persona.remember(turn, spoken)
        persona.listen_after = time.monotonic() + 30

    async def interact(
        self,
        origin: str,
        mode: str,
        source: str,
        brief: str,
        send: Send,
        design: dict | None = None,
    ) -> str:
        key = scope(origin)
        previous = persona = self.active(key)
        created = mode in {"召唤", "换一个"}
        if created:
            if mode == "召唤" and persona:
                return f"「{persona.name}」还在。可以请它接话，或先结束当前分身。"
            persona = (
                self.create_persona(origin, design)
                if design
                else await self.design(origin, brief, previous)
            )
        elif persona is None:
            return "当前没有临时人格。"
        turn, spoken = await self.reply(
            origin,
            persona,
            source,
            brief or "搭档到了，随便聊点什么。",
            first=created,
        )
        if created:
            self.personas[key] = persona
        try:
            await self.publish(key, persona, turn, spoken, send)
        except BaseException:
            if created and self.personas.get(key) is persona:
                if previous and previous.expires_at > time.monotonic():
                    self.personas[key] = previous
                else:
                    self.personas.pop(key)
            raise
        return persona.label(spoken)

    def start_job(self, key, operation, *, idle=False):
        async def run():
            try:
                return await operation()
            except Exception as error:
                logger.warning(f"人格分裂生成或发送失败 ({type(error).__name__})")
                return "分身这次没能开口，可以稍后再试。"

        task = asyncio.create_task(run(), name="personality-split-turn")
        job = self.jobs[key] = Job(task, idle)

        def clear(_):
            if self.jobs.get(key) is job:
                self.jobs.pop(key)

        task.add_done_callback(clear)
        return task

    async def run_job(
        self, key: str, operation: Callable[[], Awaitable[str]], *, idle=False
    ) -> str:
        job = self.jobs.get(key)
        if job and not job.task.done() and not job.task.cancelling():
            return "分身正在准备发言，稍后再叫它。"
        try:
            return await self.start_job(key, operation, idle=idle)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return "本次分身发言已取消。"

    def dismiss(self, key: str) -> str:
        job = self.jobs.get(key)
        persona = self.active(key)
        if job and not job.task.done():
            job.task.cancel()
        self.personas.pop(key, None)
        return "临时人格已结束。" if job or persona else "当前没有临时人格。"

    async def event_turn(self, event, mode, source, brief, design=None) -> str:
        origin = event.unified_msg_origin
        job = self.jobs.get(scope(origin))
        if job and job.idle and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)

        async def send(text: str):
            async with asyncio.timeout(20):
                await event.send(MessageChain().message(text))

        return await self.run_job(
            scope(origin),
            lambda: self.interact(origin, mode, source, brief, send, design),
        )

    @filter.command("人格分裂", alias={"split_persona"})
    async def summon_command(self, event: AstrMessageEvent, brief: GreedyStr):
        """召唤临时人格，也可用 换一个、状态 或 结束 管理当前分身。"""
        if not self.enabled() or not human_event(event):
            return
        key = scope(event.unified_msg_origin)
        brief = clean_text(brief, 800)
        if brief in {"结束", "解散", "stop"}:
            yield event.plain_result(self.dismiss(key))
            return
        if brief in {"状态", "status"}:
            persona = self.active(key)
            if persona:
                remaining = max(1, round((persona.expires_at - time.monotonic()) / 60))
                portrait = f"\n{persona.portrait}" if persona.portrait else ""
                yield event.plain_result(
                    f"「{persona.name}」还在，剩余约 {remaining} 分钟。{portrait}"
                )
            else:
                yield event.plain_result("当前没有临时人格。")
            return
        action, _, direction = brief.partition(" ")
        result = await self.event_turn(
            event,
            "换一个" if action == "换一个" else "召唤",
            "用户",
            direction if action == "换一个" else brief,
        )
        if not result.startswith("【临时人格·"):
            yield event.plain_result(result)

    @filter.command("分身", alias={"ask_persona"})
    async def ask_command(self, event: AstrMessageEvent, question: GreedyStr):
        """把一句话直接交给当前分身。"""
        if not self.enabled() or not human_event(event):
            return
        question = clean_text(question, 1200)
        if not question:
            yield event.plain_result("用法：/分身 <想对分身说的话>")
            return
        sender = clean_text(event.get_sender_name(), 40)
        result = await self.event_turn(
            event, "接话", f"用户 {sender}".strip(), question
        )
        if not result.startswith("【临时人格·"):
            yield event.plain_result(result)

    @filter.llm_tool(name="temporary_persona")
    async def persona_tool(
        self,
        event: AstrMessageEvent,
        action: str,
        message: str = "",
        name: str = "",
        persona_prompt: str = "",
        portrait: str = "",
    ) -> str:
        """你可以亲手写一个临时搭档的人格，召唤到当前私聊或群聊。用在确实有意思的时机，例如有人发起即兴段子、需要帮手或值得换个角度。搭档会独立发出署名消息。

        Args:
            action(string): 召唤、接话或状态。
            message(string): 此刻要对搭档说的话、要帮的小忙或想聊的话题。只传可公开的信息。
            name(string): 召唤时为新搭档起的短名字，要好叫好记。接话和状态时留空。
            persona_prompt(string): 召唤时由你临场写给搭档的第二人称人格提示词。写出具体偏爱、看事角度、说话方式和与你的相处方式。玩得开心也可以很安静或认真。角色设定从这段文字起步，无需套固定类型。接话和状态时留空。
            portrait(string): 召唤时给群友看的一行角色小传，写出它好玩的地方。接话和状态时留空。
        """
        if (
            not self.enabled()
            or not self.config.get("chat_tools", True)
            or not human_event(event)
        ):
            return "此会话当前无法调用临时人格。"
        key = scope(event.unified_msg_origin)
        persona = self.active(key)
        if action == "状态":
            return f"「{persona.name}」还在。" if persona else "当前没有临时人格。"
        if action not in {"召唤", "接话"}:
            return "可用操作是召唤、接话、状态。"
        if event.get_extra("personality_split_spoke"):
            return "本轮已有分身发言，请继续当前对话。"
        if action == "召唤" and persona:
            return f"「{persona.name}」还在，可调用接话。"
        design = None
        if action == "召唤" and (name or persona_prompt):
            if not clean_text(name, 24) or not clean_text(persona_prompt, 2400):
                return "请一起填写搭档的名字和你为它写的人格提示词。"
            design = {"name": name, "persona": persona_prompt, "portrait": portrait}
        result = await self.event_turn(
            event, action, "本体", clean_text(message, 1200), design
        )
        if result.startswith("【临时人格·"):
            event.set_extra("personality_split_spoke", True)
        return result

    def idle_targets(self) -> dict[str, str]:
        targets = {}
        for origin in self.config.get("idle_targets", []):
            if isinstance(origin, str):
                origin = origin.strip()
                try:
                    session = MessageSession.from_str(origin)
                except ValueError:
                    continue
                if (
                    session.message_type in TYPES
                    and session.platform_id
                    and session.session_id
                ):
                    targets.setdefault(scope(origin), origin)
        return targets

    def delay(self) -> float:
        return 60 * self.minutes(
            "idle_wait_minutes", self.minutes("idle_min_minutes", 30)
        )

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE | filter.EventMessageType.PRIVATE_MESSAGE,
        priority=200,
    )
    async def on_human_activity(self, event: AstrMessageEvent):
        if not self.enabled() or not human_event(event):
            return
        key = scope(event.unified_msg_origin)
        keys = {key}
        if event.get_extra("_session_isolated") and event.get_group_id():
            keys.add(f"{event.get_platform_id()}:GroupMessage:{event.get_group_id()}")
        for affected in keys:
            if affected in self.due:
                self.due[affected] = time.monotonic() + self.delay()
            job = self.jobs.get(affected)
            if job and job.idle:
                job.task.cancel()
        persona = self.active(key)
        if not persona:
            return
        ticket = object()
        persona.latest = ticket
        event.set_extra("personality_split_ticket", ticket)
        text = event.get_message_str().strip()
        if not text or text.startswith(
            ("/", "人格分裂", "分身 ", "split_persona", "ask_persona")
        ):
            return
        sender = clean_text(event.get_sender_name(), 60) or "用户"
        persona.heard.append({"发言者": sender, "发言": clean_text(text, 600)})
        if self.config.get("chime_in", True) and persona.addressed_by(text):
            result = await self.event_turn(event, "接话", f"用户 {sender}", text)
            if result.startswith("【临时人格·"):
                event.set_extra("personality_split_spoke", True)
                event.stop_event()
        elif not event.is_at_or_wake_command:
            self.queue_comment(event, persona, ticket)

    @filter.on_agent_done(priority=-1500)
    async def after_main(self, event: AstrMessageEvent, run_context, response):
        ticket = event.get_extra("personality_split_ticket")
        if (
            not ticket
            or event.get_extra("personality_split_spoke")
            or event.is_stopped()
        ):
            return
        if any(
            event.get_extra(key)
            for key in (
                "agent_stop_requested",
                "agent_user_aborted",
                "san_si_er_xing.superseded",
            )
        ):
            return
        text = getattr(response, "completion_text", "")
        if (
            getattr(response, "role", "") != "assistant"
            or not text
            or getattr(response, "tools_call_name", None)
        ):
            return
        event.set_extra("personality_split_main", text)

    @filter.after_message_sent(priority=-1500)
    async def after_main_sent(self, event: AstrMessageEvent):
        self.observe_main(event, ResultContentType.LLM_RESULT)

    @filter.on_decorating_result(priority=-1500)
    async def after_main_stream(self, event: AstrMessageEvent):
        self.observe_main(event, ResultContentType.STREAMING_FINISH)

    def observe_main(self, event, result_type):
        result = event.get_result()
        text = event.get_extra("personality_split_main")
        if (
            not text
            or not result
            or result.result_content_type != result_type
            or event.is_stopped()
        ):
            return
        event.set_extra("personality_split_main", None)
        persona = self.active(scope(event.unified_msg_origin))
        ticket = event.get_extra("personality_split_ticket")
        if persona and persona.latest is ticket:
            persona.heard.append({"发言者": "本体", "发言": clean_text(text, 600)})
            self.queue_comment(event, persona, ticket)

    def queue_comment(self, event, persona, ticket):
        if not self.config.get("chime_in", True):
            return
        if time.monotonic() < persona.listen_after:
            return
        if not event.get_message_str().strip():
            return
        origin = event.unified_msg_origin
        key = scope(origin)
        job = self.jobs.get(key)
        if job and not job.task.done() and not job.task.cancelling():
            return
        self.start_job(key, lambda: self.comment(origin, persona, ticket), idle=True)

    async def comment(self, origin, persona, ticket):
        # Let the conversation settle, and prefer the most recent message.
        await asyncio.sleep(2)
        key = scope(origin)
        if self.active(key) is not persona or persona.latest is not ticket:
            return ""
        if not await self.background_allowed(origin) or not self.companions.allows_idle(
            origin
        ):
            return ""
        turn, text = await self.choose_line(
            origin, persona, {"最近聊天": list(persona.heard)}
        )
        if (
            text
            and self.enabled()
            and self.config.get("chime_in", True)
            and persona.latest is ticket
            and self.companions.allows_idle(origin)
            and await self.background_allowed(origin)
        ):
            await self.publish(
                key,
                persona,
                turn,
                text,
                lambda line: self.send_background(origin, line),
            )
        return ""

    async def background_allowed(self, origin: str) -> bool:
        session = MessageSession.from_str(origin)
        platform = self.context.get_platform_inst(session.platform_id)
        if not platform or not getattr(
            platform.meta(), "support_proactive_message", True
        ):
            return False
        config = self.context.get_config(umo=origin)
        if not config.get("provider_settings", {}).get("enable", True):
            return False
        allowed = config.get("plugin_set", ["*"])
        star = self.context.get_registered_star(PLUGIN)
        if not any(
            item in allowed for item in ("*", PLUGIN, getattr(star, "plugin_id", ""))
        ):
            return False
        return (
            await SessionServiceManager.is_session_enabled(origin)
            and await SessionServiceManager.is_llm_enabled_for_session(origin)
            and await SessionPluginManager.is_plugin_enabled_for_session(origin, PLUGIN)
        )

    async def choose_line(self, origin, persona, prompt, *, first=False):
        turn = json.dumps(prompt, ensure_ascii=False)
        raw = await self.model(
            origin,
            f"{SPEAK}\n你的名字是{persona.name}。\n{persona.prompt}"
            + (f"\n{FIRST_LINE}" if first else "")
            + f"\n{OPTIONAL}",
            turn,
            persona.history,
        )
        return turn, dialogue_text(clean_text(object_reply(raw).get("say"), 420), 420)

    async def send_background(self, origin, line):
        session = MessageSession.from_str(origin)
        platform = self.context.get_platform_inst(session.platform_id)
        if platform is None:
            raise RuntimeError("Message adapter is unavailable")
        chain = MessageChain().message(line)
        async with asyncio.timeout(20):
            if platform.meta().name == "wechat_native":
                from ..astrbot_plugin_wechat_native.event import session_target

                thread = session_target(
                    session.session_id, platform.native_config.account_id
                )
                if not await platform.send_chain(thread, chain):
                    raise RuntimeError("WeChat Native did not confirm delivery")
            else:
                # Avoid storing spontaneous dialogue in the main agent's history.
                await platform.send_by_session(session, chain)

    async def idle_exchange(self, key: str, origin: str) -> str:
        if not await self.background_allowed(origin):
            return ""
        lease = self.companions.claim(origin)
        if not lease:
            return ""
        try:
            persona = self.active(key)
            created = persona is None
            if created:
                base = await self.main_persona(origin)
                raw = await self.model(
                    origin,
                    f"{base}\n{IDLE_PLAN}",
                    json.dumps(self.companions.mood(origin), ensure_ascii=False),
                    provider_key="idle_provider_id",
                )
                plan = object_reply(raw)
                topic = clean_text(plan.get("topic"), 500)
                if not topic:
                    return ""
                persona = self.create_persona(origin, plan)
                persona.topic = topic
            turn, text = await self.choose_line(
                origin,
                persona,
                {
                    "场合": "本体闲下来，请你来聊聊这个话题。"
                    if created
                    else "会话安静了一会儿。",
                    "话题线索": persona.topic,
                    "最近聊天": list(persona.heard),
                },
                first=created,
            )
            if (
                not text
                or not self.enabled()
                or not self.config.get("idle_enabled", True)
                or key not in self.idle_targets()
                or not await self.background_allowed(origin)
                or not self.companions.current(lease)
                or not self.companions.allows_idle(origin)
            ):
                return ""
            if created:
                self.personas[key] = persona
            try:
                await self.publish(
                    key,
                    persona,
                    turn,
                    text,
                    lambda line: self.send_background(origin, line),
                )
            finally:
                if (
                    created
                    and not persona.history
                    and self.personas.get(key) is persona
                ):
                    self.personas.pop(key)
            self.companions.sent(lease, origin, text)
            if created:
                # The main persona gets the actual line the companion delivered.
                await asyncio.sleep(2)
                raw = await self.model(
                    origin,
                    f"{base}\n{MAIN_OPTIONAL}",
                    json.dumps({"搭档刚刚说": text}, ensure_ascii=False),
                    provider_key="idle_provider_id",
                )
                response = dialogue_text(
                    clean_text(object_reply(raw).get("say"), 420), 420
                )
                if (
                    response
                    and self.enabled()
                    and self.config.get("idle_enabled", True)
                    and key in self.idle_targets()
                    and self.active(key) is persona
                    and await self.background_allowed(origin)
                    and self.companions.current(lease)
                    and self.companions.allows_idle(origin)
                ):
                    await self.send_background(origin, f"【本体】\n{response}")
                    persona.heard.append(
                        {
                            "发言者": "本体",
                            "发言": response,
                        }
                    )
            return ""
        finally:
            self.companions.release(lease)

    async def idle_tick(self):
        now = time.monotonic()
        for key in list(self.personas):
            self.active(key)
        targets = (
            self.idle_targets()
            if self.enabled() and self.config.get("idle_enabled", True)
            else {}
        )
        self.due = {
            key: self.due[key] if key in self.due else now + self.delay()
            for key in targets
        }
        ready = sorted(self.due, key=self.due.__getitem__)
        for key in ready:
            if self.due[key] > now:
                return
            self.due[key] = now + self.delay()
            if key in self.jobs:
                continue
            await self.run_job(
                key, lambda: self.idle_exchange(key, targets[key]), idle=True
            )
            return

    async def idle_loop(self):
        while not self.closing:
            try:
                await self.idle_tick()
            except Exception as error:
                logger.warning(f"人格分裂空闲调度失败 ({type(error).__name__})")
            await asyncio.sleep(15)

    async def initialize(self):
        self.idle_worker = asyncio.create_task(
            self.idle_loop(), name="personality-split-idle"
        )

    async def terminate(self):
        self.closing = True
        tasks = [job.task for job in self.jobs.values()]
        if self.idle_worker:
            tasks.append(self.idle_worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.personas.clear()
        self.jobs.clear()
        self.due.clear()
