from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from uuid import uuid4

DESIGN = """创作一个临时的虚构人格，作为本体的同伴、辩友或帮手。
设计鲜明的性格、句式、关注点和与本体的关系，可以幽默，也可以认真。
资料仅供创作参考，不需要在设定中重述资料。分身在诞生前没有任何记忆。
只返回 JSON 对象，字段为 name（简短显示名）和 persona（第二人称角色设定）。"""

SPEAK = """你是独立的临时人格。用自己的语气说话。你可以吐槽、质疑、补一个点子，
也可以认真帮忙。只写你实际要发的短消息，别复述来龙去脉、介绍规则或代替别人说话。
「最近聊天」是你在场时听到的公开消息，按顺序排列。说话人可能不同。其他资料只用于理解场合。"""

IDLE_PLAN = """你闲下来了。结合自己的性格和心情，想想有没有具体又有趣的理由找个临时搭档。
例如谁能拆穿一个脑洞，谁会对一件小事有完全不同的看法。没有具体兴趣就安静。
只返回 JSON。想召唤就给出 {"brief":"搭档的方向","topic":"想交给搭档的话题"}，否则返回 {}。"""

OPTIONAL = """你可以主动开口，也可以继续做自己的事。只有真的有个新发现、好笑的接梗、
能帮上忙的意见，或有人在叫你时才发言。人还在讨论就给人留空间。别寒暄凑数，
别抢正在回答的问题，别为了轮到你而接话。已经说完可以安静，有新想法也可以自己起话头。
只返回 JSON。开口就填 {"say":"实际发言"}，愿意安静就返回 {}。"""

MAIN_OPTIONAL = """临时搭档刚刚自己说了一句话。以你平常的口吻听一听。
你可以安静，也可以在确实有意思时追问、接梗或反驳。不要复述对方的话，也别把
这当成必须回答的问题。只返回 JSON，想说就填 {"say":"实际发言"}，否则返回 {}。"""


def clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def object_reply(text: str) -> dict:
    match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text.strip(), re.DOTALL | re.I)
    try:
        value = json.loads(match[1] if match else text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def dialogue_text(text: str, limit: int) -> str:
    # Each public block gets its identity from the plugin.
    text = re.sub(r"(?m)^\s*【(?:临时人格[^】]*|本体)】\s*", "", text)
    return clean_text(text, limit)


@dataclass
class Persona:
    name: str
    prompt: str
    expires_at: float
    origin: str = ""
    topic: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    history: list[dict[str, str]] = field(default_factory=list)
    heard: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=6))
    latest: object | None = None
    listen_after: float = 0

    @classmethod
    def from_model(cls, text: str, deadline: float) -> Persona:
        details = object_reply(text)
        name = " ".join(clean_text(details.get("name"), 24).split())
        name = re.sub(r"[【】\[\]<>@\x00-\x1f\x7f]", "", name).strip()
        prompt = clean_text(details.get("persona"), 2000)
        if not name or not prompt:
            raise ValueError("Invalid generated persona")
        return cls(name, prompt, deadline)

    def label(self, text: str) -> str:
        return f"【临时人格·{self.name}】\n{text}"

    def addressed_by(self, text: str) -> bool:
        text = text.lstrip("@＠").lstrip()
        if text == self.name:
            return True
        if not text.startswith(self.name):
            return False
        tail = text[len(self.name) :]
        return bool(
            re.match(r"^[\s，,：:、！!？?]|^(?:你|能不能|可以|觉得|快来)", tail)
        )

    def remember(self, incoming: str, reply: str) -> None:
        self.history.extend(
            (
                {"role": "user", "content": incoming},
                {"role": "assistant", "content": reply},
            )
        )
        self.history = self.history[-12:]
