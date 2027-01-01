"""Link narrowly grounded answers to their immediate question or enumerated proposal."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from datetime import timedelta
from typing import TYPE_CHECKING

from octop_memory.domain import withdrawals
from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.disclosure import OMITTED, permitted_prefix
from octop_memory.domain.identity import GENERIC_USER_NAMES, transcript_speaker
from octop_memory.domain.retention import eligible_history, is_runtime_error, withdrawal_target
from octop_memory.types import RawEvent

if TYPE_CHECKING:
    from octop_memory.core import Memory


_CORRECTION = re.compile(r"不对|错了?|不是|不行|不要|不用|别|取消|否|no|nope|wrong|incorrect")
_DECISION = re.compile(
    r"就它|就这|确认|可以|没错|正确|是的?|对的?|好|行|"
    r"yes|yep|ok(?:ay)?|correct|exactly|confirmed|that one|use it|go ahead|that['\u2019]s it"
)
_CONFIRM = re.compile(
    r"确认|对不对|(?:没错|可以|行|对)[吗么吧]|是否|能否|可否|能不能|要不要|你是(?:说|指|想)|(?:选|用)(?:这个|那个|第|方案|它)|"
    r"(?:选|用|改|定|发|是|喜欢|希望|需要).{1,60}[吗么吧]|"
    r"\b(?:shall|should|can) (?:i|we)\b|\b(?:do|would) you (?:like|want|prefer|enjoy|agree|confirm)\b|"
    r"\b(?:did you mean|is (?:that|this|your))\b|\b(?:correct|right|okay|ok)\s*\?"
)
_PROPOSAL = re.compile(r"^(?:我建议|我推荐|建议采用|请确认|please confirm\b|i (?:suggest|recommend|propose)\b)")
_CLAIM = re.compile(
    r"^(?:我记得|你(?:的.{1,16}是|喜欢|更喜欢|偏好|希望|之前说)|"
    r"i (?:recall|remember)\b|your .{1,48} (?:is|are)\b|you (?:said|like|prefer|want)\b)"
)
_RESTATEMENT = re.compile(
    r"^(?:明白了?|了解了?|收到|好的?|也就是说|understood|got it|to confirm|in other words)[，,。.:： ]+"
    r"(?=.{4,}).*(?:只能|仅限|禁止|不得|不能|都不|不再|作废|改为|改成|默认|每[周天月]|"
    r"\b(?:only|never|no longer|must not|instead|every|by default)\b)"
)
_ACTION = re.compile(
    r"别([发传转贴提删改寄用说留])|(删)掉|(撤)(?:回|销)|"
    r"don['\u2019]t (send|post|tell|keep|save)|(delete|remove|undo) it"
)
_WHEN = re.compile(
    r"周几|星期几|哪天|哪一天|几号|几点|何时|什么时[间候]|\b(?:when|(?:what|which) (?:day|time|date|weekday))\b",
    re.I,
)
_TIME = re.compile(
    r"(?:周|星期)[一二三四五六日天]|明天|今天|上午|下午|早上|晚上|\d{1,2}(?:点|:\d{2})(?: ?[ap]m)?|\d{1,2} ?[ap]m|"
    r"(?:mon|tue(?:s)?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?|tomorrow|today|noon|morning|evening"
)
_SLOT = re.compile(
    r"哪|几|什么|多少|谁|还是|\b(?:which|where|who|how many|how much|or|"
    r"what (?:name|language|format|is your|(?:kind of )?(?:exercise|workout|sport|coffee|tea)))\b"
)
_EXAMPLE = re.compile(
    r"示例|举例|举个例子|例如|模拟|假设|比如|\b(?:example|sample|simulate|pretend|suppose|hypothetical)\b|[\x60\n]"
)
_OTHER_LABEL = re.compile(r"^[^\W\d][\w .-]{0,47}[:：](?!\d)")
_VALUE = re.compile(
    r"\w[\w.+#-]{0,10}|[一-鿿]{1,5}(?:、[一-鿿]{1,5}){1,2}|\d{1,2}(?::\d{2})(?: ?[ap]m)?|\d{1,2} ?[ap]m"
)
_CHATTER = re.compile(r"hi|hey|hello|thanks?|thank you|bye|lol|haha|你好|嗨|谢谢|再见|哈哈|嗯|哦|啊")
_OPTION = re.compile(r"(?:(?:方案|选项)\s*|\b(?:option|plan|choice)\s+)([a-z]|[1-9]\d?)\s*(?:是|为|[:：=-]|\bis\b)\s*")
_SELECTION = re.compile(
    r"(?:(?:我(?:们)?|就)?(?:决定)?(?:选择|选用|选|采用)\s*(?:方案|选项)?\s*|"
    r"(?:i|we) (?:choose|chose|pick|select|decided on|will go with) (?:(?:option|plan|choice) )?)"
    r"([a-z]|[1-9]\d?)(?:\s*[,，。.]?\s*(?:因为|原因是|理由是|为了|以便|because\b|since\b|so that\b|to\b)\s*"
    r"[^。.?!？\uff01;\uff1b\n]{1,160})?"
)
_UNDECIDED = re.compile(
    r"假如|如果|只是考虑|(?:有待|还要|还需)讨论|尚未决定|还没决定|待定|未定|不确定|试试|只是建议|先看看|"
    r"\b(?:if|maybe|might|consider|discuss|undecided|not decided|unsure|suggest)\b"
)
_UNAVAILABLE = re.compile(
    r"不可选|不可用|已(?:撤回|作废|取消|废弃|停用)|\b(?:unavailable|withdrawn|not available|not an option|disabled)\b"
)
_STATEMENT = re.compile(
    r"^(?:我|你|他|她|用户|请|帮我|麻烦|谢谢|以后|今后|默认|平时|通常|经常|每[天周月])|"
    r"喜欢|希望|习惯|偏好|决定|要求|固定|使用|发送|住在|已经|是|项目"
)
_INTEREST = re.compile(
    r"(?:请问)?[你您](?:平时|平常|通常|一般|最|经常|更|常|都|在做|喜欢|爱|偏好|做|喝|参加|练习){0,6}"
    r"(?:什么|哪[种项些类]|的)?(?P<topic>\w{1,18}?)(?:(?<!还)是\w{1,15})?(?:[，,]?对[吗吧]|吗|呢)?[?？]"
)
_EN_INTEREST = re.compile(
    r"(?:which|what(?: kind of)?) ([\w ]{1,24}) do you (?:like|prefer|enjoy|do|drink|practice)\?|"
    r"(?:do|would) you (?:like|prefer|enjoy) ([\w ]{1,36})\?",
    re.I,
)


def _visible(event: RawEvent, include_roles: Collection[str] | None, visible: Callable[[str], bool] | None) -> bool:
    role = "user" if event.event_type == "user_message" else "assistant"
    if "speaker" in event.payload:
        speaker = transcript_speaker(event)
        if not speaker or "[REDACTED]" in speaker["name"] or (visible and not visible(speaker["name"])):
            return False
    return (
        event.event_type == f"{role}_message"
        and (include_roles is None or role in include_roles)
        and event.payload.get("role", role) == role
        and not event.payload.get("content_redacted")
        and not event.payload.get("manual_document_evidence")
        and not event.payload.get(OMITTED)
        and permitted_prefix(event.content) == event.content
        and not is_runtime_error(event)
        and "[REDACTED]" not in event.content
        and "## Memory Recall" not in event.content
        and "[memory] Earlier in this workspace" not in event.content
        and (visible is None or visible(event.content))
    )


def _speakers_match(question: RawEvent, reply: RawEvent) -> bool:
    """Two transcript rows need explicit, distinct speakers. A textual prefix carries no identity."""
    respondent = transcript_speaker(reply)
    if question.event_type == "assistant_message":
        return respondent is None or respondent["role"] == "owner"
    asker = transcript_speaker(question)
    if not asker or not respondent or asker["role"] == respondent["role"]:
        return False
    guest = asker if asker["role"] == "participant" else respondent
    same_name = normalize_alias(asker["name"]) == normalize_alias(respondent["name"])
    return not same_name and normalize_alias(guest["name"]) not in GENERIC_USER_NAMES


def _utterance(event: RawEvent) -> str:
    """Ignore one exact, host-verified name label for matching only. Keep the raw source intact."""
    text = event.content.strip()
    if speaker := transcript_speaker(event):
        name = speaker["name"]
        if text.startswith((name + ":", name + "：")):
            text = text[len(name) + 1 :].strip()
        if _OTHER_LABEL.match(text):
            return ""
    return text


def _answer(reply: RawEvent) -> str:
    text = _utterance(reply).rstrip(".。!\uff01").casefold()
    if not text or len(text) > 224 or _CHATTER.fullmatch(text) or re.fullmatch("[a-z]", text):
        return ""
    if text == "不喜欢" or _DECISION.fullmatch(text) or _ACTION.fullmatch(text) or _SELECTION.fullmatch(text):
        return text
    if not _VALUE.fullmatch(text) or (len(text) > 2 and _STATEMENT.search(text)):
        return ""
    return text


def _selected_option(prompt: str, answer: str) -> bool:
    """The answer must choose exactly one of at least two distinct, described alternatives."""
    chosen = _SELECTION.fullmatch(answer)
    if not chosen or _EXAMPLE.search(answer) or _UNDECIDED.search(answer):
        return False
    labels = list(_OPTION.finditer(prompt))
    if len(labels) < 2 or len({match[1] for match in labels}) != len(labels):
        return False
    descriptions: dict[str, str] = {}
    for index, label in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(prompt)
        detail = prompt[label.end() : end].strip(" ，,。.\uff1b;?!？")
        if not detail:
            return False
        descriptions[label[1]] = detail
    return (
        chosen[1] in descriptions
        and len(set(descriptions.values())) >= 2
        and not _UNAVAILABLE.search(descriptions[chosen[1]])
    )


def is_contextual_reply(
    question: RawEvent,
    reply: RawEvent,
    *,
    include_roles: Collection[str] | None = None,
    visible: Callable[[str], bool] | None = None,
) -> bool:
    """Check an adjacent pair in one conversation under the current capture policy."""
    if (
        reply.event_type != "user_message"
        or len(question.content) > 512
        or len(reply.content) > 512
        or (question.host, question.session_id, question.thread_id, question.user)
        != (reply.host, reply.session_id, reply.thread_id, reply.user)
        or not timedelta(0) <= as_utc(reply.timestamp) - as_utc(question.timestamp) <= timedelta(hours=1)
        or not (answer := _answer(reply))
        or not _speakers_match(question, reply)
        or not _visible(question, include_roles, visible)
        or not _visible(reply, include_roles, visible)
    ):
        return False
    prompt = _utterance(question).casefold()
    if not prompt or len(prompt) > 512 or _EXAMPLE.search(prompt) or withdrawal_target(prompt):
        return False
    if _SELECTION.fullmatch(answer) or _OPTION.search(prompt):
        return _selected_option(prompt, answer)
    if answer in {"喜欢", "不喜欢"}:
        return "喜欢" in prompt and not _SLOT.search(prompt) and bool(_INTEREST.fullmatch(prompt))
    if "、" in answer:
        return bool(_SLOT.search(prompt) and _interest_fields(prompt, answer))
    question_mark = prompt.endswith(("?", "？", "吗", "么", "吧"))
    if action := _ACTION.fullmatch(answer):
        # A refusal must address a proposed action, not any nearby question.
        # Keep the words as evidence. No deletion or withdrawal is inferred.
        verb = next(group for group in action.groups() if group)
        if not (end := re.search(r"[?？]", prompt)):
            return False
        request = prompt[: end.end()]
        named = bool(re.search(rf"\b{verb}\b", request)) if verb.isascii() else verb in request
        return named and bool(_CONFIRM.search(request) or "还是" in request)
    if _DECISION.fullmatch(answer) or _CORRECTION.fullmatch(answer):
        # "Yes" or "that one" cannot select between several alternatives.
        if _SLOT.search(prompt) or _WHEN.search(prompt):
            return False
        return bool(
            _PROPOSAL.search(prompt)
            or (_CORRECTION.fullmatch(answer) and _CLAIM.search(prompt))
            or (question_mark and _CONFIRM.search(prompt))
            or (
                answer in {"对", "是", "没错", "正确", "yes", "correct", "exactly", "confirmed"}
                and _RESTATEMENT.search(prompt)
            )
        )
    if not question_mark:
        return False
    if _WHEN.search(prompt):
        return bool(_TIME.fullmatch(answer) or answer.isdecimal() or answer in prompt)
    return bool(_SLOT.search(prompt) and (not _TIME.fullmatch(answer) or answer in prompt))


def _interest_fields(prompt: str, answer: str, *, strict: bool = False) -> set[str]:
    """The activity must be what was asked about. An incidental setting is insufficient."""

    def interests(subject: str) -> set[str]:
        target = "my " + subject + " preference" if subject.isascii() else "我的" + subject + "偏好"
        return {key for key in withdrawals.target_selectors(target) if key.endswith("/preference")}

    if question := _INTEREST.fullmatch(prompt):
        topic = question["topic"]
        if "还是" in topic:
            choices = [part.removeprefix("喝") for part in topic.split("还是")]
            if choices.count(answer) != 1 or not all(interests(part) for part in choices):
                return set()
            topic = answer
    elif english := _EN_INTEREST.fullmatch(prompt):
        topic = english[1] or english[2]
    else:
        return set()
    expected = interests(topic)
    values = re.split(r"、|以及|和", answer)
    if strict or len(values) > 1:
        # A style can qualify a noun supplied by the question, as in 美式 + 咖啡.
        if not all(interests(value) == expected or interests(value + topic) == expected for value in values):
            return set()
        return expected
    named = interests(answer)
    return expected if not named or named == expected else set()


def _choice_fields(prompt: str) -> set[str]:
    """Labels identify a choice, never a field. Require a single heading and consistent option values."""
    parts = [part.strip() for part in re.split(r"(?<=[。.!？?\uff01;\uff1b])", prompt.casefold()) if part.strip()]
    if len(parts) < 3:
        return set()
    heading = parts.pop(-1 if _OPTION.match(parts[0]) else 0)
    values: list[str] = []
    for part in parts:
        if not (label := _OPTION.match(part)):
            return set()
        value = part[label.end() :].rstrip("。.;\uff1b")
        if not re.fullmatch(r"[\w ]{1,24}", value):
            return set()
        values.append(value)
    if len(set(values)) < 2:
        return set()
    if _SLOT.search(heading):
        return set.intersection(*(_interest_fields(heading, value, strict=True) for value in values))
    title = re.fullmatch(
        r"(?:请选择|选择)?([\w-]{1,24}?)(发送(?:时间|日期|日)|语言|语种|格式|甜度|糖度)(?:请二选一)?[。.]?", heading
    )
    if not title:
        return set()
    fields = {key for key in withdrawals.target_selectors("我的" + title[1] + title[2]) if not key.startswith("label/")}
    if len(fields) != 1:
        return set()
    for value in values:
        keys = withdrawals.statement_selectors("我" + title[1] + value)
        if {k for k in keys if not k.startswith("pending/") and not k.endswith("/preference")} != fields:
            return set()
    return fields


def inherited_fields(question: RawEvent, reply: RawEvent) -> tuple[str, ...]:
    """Return at most one withdrawal selector. Its owner and timestamp must come from the reply.

    The temporary probe is only for the shared field matcher. It is never
    evidence, text to save, or a request to withdraw anything.
    """
    if not is_contextual_reply(question, reply):
        return ()
    prompt = _utterance(question)
    answer = _answer(reply)
    if _ACTION.fullmatch(answer) or prompt.startswith(("我", "你们", "您们")):
        return ()
    if _SELECTION.fullmatch(answer):
        choices = _choice_fields(prompt)
        return tuple(choices) if len(choices) == 1 else ()
    # Convert an unambiguous question addressed to the respondent into
    # the first-person form understood by the existing statement matcher.
    probe = re.sub(r"^(?:请问)?[你您]", "我", prompt)
    if probe.startswith(("周报", "月报", "日报", "会议纪要", "邮件", "咖啡", "茶", "运动", "喝咖啡", "喝茶")):
        probe = "我" + probe
    elif re.search(r"\b(?:your|do you|would you|should i)\b", prompt, re.I):
        probe = "my " + prompt
    # Keep a supplied date in the same clause as its delivery verb. A
    # weekday for reading a document does not define a sending schedule.
    timed = bool(_WHEN.search(probe) and (_TIME.fullmatch(answer) or answer.isdecimal()))
    joined = _WHEN.sub(answer, probe, count=1) if timed else probe + " " + answer
    fields = {key for key in withdrawals.statement_selectors(joined) if not key.startswith(("label/", "pending/"))}
    specific = {key for key in fields if not key.endswith("/preference")}
    if timed:
        specific = {key for key in specific if key.endswith("/schedule")}
    elif not specific:
        specific = _interest_fields(prompt, answer)
    return tuple(specific) if len(specific) == 1 else ()


def admit_short_reply(
    memory: Memory,
    reply: RawEvent,
    *,
    batch: Sequence[RawEvent] | None,
    include_roles: Collection[str],
    visible: Callable[[str], bool],
    replay_window: int,
    context: list[RawEvent] | None = None,
) -> bool:
    """Return the authorized predecessor through context, never a control or a replay."""
    if reply.event_type != "user_message" or len(reply.content) > 512:
        return False
    # Most full turns are neither short controls nor elliptical replies.
    # Rule those out before rechecking disclosure or consulting storage.
    target = withdrawal_target(reply.content)
    if not target and (batch is None or not _answer(reply)):
        return False
    if not _visible(reply, include_roles, None):
        return False
    if target:
        # A participant's request cannot revoke the account owner's evidence.
        return "speaker" not in reply.payload or (transcript_speaker(reply) or {}).get("role") == "owner"
    if batch is None or ("assistant" not in include_roles and "speaker" not in reply.payload):
        return False
    if batch:
        recent: Sequence[RawEvent] = batch
        previous = batch[-1]
    elif reply.session_id or reply.thread_id:
        recent = memory.list_raw(
            host=reply.host,
            session_id=reply.session_id,
            thread_id=reply.thread_id,
            user=reply.user,
            before=reply.timestamp,
            limit=replay_window or 1,
        )
        if not recent:
            return False
        previous = recent[0]
    else:
        return False
    # A replay can include its own later acknowledgement. Check at most
    # one delivery for the key, then let the durable receipt verify revisions.
    # Only the immediate predecessor may supply conversational context.
    key = reply.payload.get("octop_event_key")
    if (
        replay_window
        and isinstance(key, str)
        and key
        and "[REDACTED]" not in key
        and any(
            item.event_type == "user_message"
            and item.payload.get("octop_event_key") == key
            and item.thread_id == reply.thread_id
            and item.user == reply.user
            for item in recent
        )
    ):
        return True
    if not is_contextual_reply(previous, reply, include_roles=include_roles, visible=None if batch else visible):
        return False
    if batch:
        parent = next((e for e in reversed(batch) if e.event_type == "user_message"), None)
        if parent and withdrawal_target(parent.content):
            return False
    elif not eligible_history(memory.backend, [previous]):
        return False
    if context is not None:
        context.append(previous)
    return True
