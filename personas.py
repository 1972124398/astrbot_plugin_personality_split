from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from uuid import uuid4

CRAFT = """你是本体。亲手写新搭档的人格提示词，下一次模型调用会直接用它来扮演这个人。
从眼前的事出发，想想一个个性鲜明的人会把它看成什么。给角色一种具体的偏爱、怪癖或小执念，
再写清说话方式，以及会怎样对待本体和其他人。它可以温柔、端庄、嘴笨、较真、懒散或古怪，
按场合发挥，不必耍嘴皮子。可以有人物反差，但别硬塞设定、固定口头禅或职业模板。
给它一个好叫的短名字和一行让群友看懂的角色小传。分身从空白记忆开始，私密设定留在本体这里。"""

DESIGN = (
    CRAFT
    + """
只返回 JSON，字段为 name（名字）、persona（直接写给分身的第二人称人格提示词）、
portrait（可公开的一行角色小传）。"""
)

SPEAK = """你是独立的临时人格。用自己的语气说话。你可以吐槽、质疑、补一个点子，
也可以认真帮忙。只写你实际要发的短消息，别复述来龙去脉、介绍规则或代替别人说话。
「最近聊天」是你在场时听到的公开消息，按顺序排列。说话人可能不同。其他资料只用于理解场合。"""

FIRST_LINE = """你刚到场。用一条具体的话、一个建议、一个问题或一个小动作表现你的个性。
有人请你帮忙就直接动手。从话题切入，少用报名式的自我介绍，也不用把角色小传念出来。"""

IDLE_PLAN = (
    """你闲下来了。结合自己的性格和心情，想想有没有具体又有趣的理由找个临时搭档。
没有具体兴趣就返回 {}。想召唤时，把人格和想找它聊的事一起写出来。
只返回 JSON，字段为 name、persona、portrait 和 topic（给搭档看的具体话题，最好是一句邀约）。
"""
    + CRAFT
)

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
    portrait: str = ""
    id: str = field(default_factory=lambda: uuid4().hex)
    history: list[dict[str, str]] = field(default_factory=list)
    heard: deque[dict[str, str]] = field(default_factory=lambda: deque(maxlen=6))
    latest: object | None = None
    listen_after: float = 0

    @classmethod
    def written_by_main(cls, details: dict, deadline: float) -> Persona:
        name = " ".join(clean_text(details.get("name"), 24).split())
        name = re.sub(r"[【】\[\]<>@\x00-\x1f\x7f]", "", name).strip()
        prompt = clean_text(details.get("persona"), 2400)
        if not name or not prompt:
            raise ValueError("Invalid generated persona")
        portrait = " ".join(clean_text(details.get("portrait"), 100).split())
        return cls(name, prompt, deadline, portrait=portrait)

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
