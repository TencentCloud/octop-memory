"""Deterministic, owner-scoped withdrawal selectors for short user turns.

A selector combines an object with a field. A bare object, language, or
date is never enough. Only a literal user correction compares two supplied statements.
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING

from octop_memory.domain.evidence_values import _UNITS

if TYPE_CHECKING:
    from octop_memory.types import Candidate

_SENTENCE = re.compile(
    r"(?<=[。！？；;!\n])|(?<=\.)\s+|[,，](?=\s*(?:从现在起|今后|以后|每周|每星期|请忘|忘掉|请记住|"  # noqa: RUF001
    r"(?:周|星期)[一二三四五六日天](?:固定|坚持|都会)|from now on\b))",
    re.I,
)
_POLITE = r"(?:谢谢[你您]?|多谢|好的|麻烦了|辛苦了|thanks?|thank you|okay|ok)[。.!\uff01]?"
_COURTESY = re.compile(_POLITE, re.I)
_COURTESY_EDGE = re.compile(rf"^{_POLITE}[,，]\s*|[,，]\s*{_POLITE}$", re.I)
_USER = re.compile(
    r"^(?:请(?:帮我)?|我(?:的|想|希望|要|一直|喜欢|通常|习惯|偏好|需要|对)?|以后|今后|从现在起|默认|每次|"
    r"my |i |please |from now on\b|always )",
    re.I,
)
_PROXY = re.compile(
    r"(?:给|帮|替|关于|他说|她说|朋友|同事|客户|家人|爸|妈|妻子|丈夫|别人|他们|她的|他的|例如|假设|举例|如果|"
    r"我的(?!(?:[周月日]报|会议纪要|邮件|咖啡|茶|运动)的)[\u4e00-\u9fff]{1,5}的|[“”「」『』\x22]|"
    r"\b(?:his|her|their|our|example|said|if|suppose|colleague|friend|customer)\b|['\u2019]s\b)",
    re.I,
)
_OBJECTS = {
    "weekly report": r"周报|每周(?:工作)?(?:报告|摘要|总结)|\bweekly (?:reports?|summar(?:y|ies)|updates?)\b",
    "monthly report": r"月报|每月(?:工作)?(?:报告|摘要|总结)|\bmonthly (?:reports?|summar(?:y|ies))\b",
    "daily report": r"日报|每日(?:工作)?(?:报告|摘要|总结)|\bdaily (?:reports?|summar(?:y|ies))\b",
    "minutes": r"会议纪要|\bmeeting minutes\b",
    "email": r"(?:电子)?邮件|\be-?mails?\b",
    "tea": r"(?:[奶红绿喝对点买]|(?<![一-鿿])|(?<=[的欢好我]))茶(?![杯壶具馆店园叶])|\bteas?\b",
    "coffee": r"拿铁(?:咖啡)?|(?:美式|黑|冰|热)?咖啡|\b(?:coffee|latte|espresso)s?\b",
    "exercise": (
        r"运动|锻炼|跑步|慢跑|游泳|健身|瑜伽|骑行|羽毛球|乒乓球|网球|篮球|排球|足球|徒步|爬山|跳绳|滑雪|"
        r"\b(?:sports?|workouts?|exercises?|swimming|running|yoga|cycling|jogging|badminton|tennis|"
        r"basketball|volleyball|soccer|football|hiking|skiing)\b"
    ),
}
# Explicit control label, then evidence marker. These are local language
# conventions, not a classifier for implicit, sensitive, or third-party facts.
_FIELDS = {
    "language": (
        r"(?:写作|撰写|使用)?语言|语种|\blanguage\b",
        r"(?:中|英|日|法|德|韩|西班牙)文|(?:汉|英|日|法|德|韩|西班牙)语|双语|"
        r"\b(?:chinese|english|french|german|spanish|japanese|bilingual)\b",
    ),
    "format": (
        r"(?:文件|文档|导出)?格式|\b(?:file )?format\b",
        r"\b(?:pdf|docx?|xlsx?|html|markdown|csv|txt)\b|纯文本|表格",
    ),
    "schedule": (
        r"(?:发送|送达|推送|投递)(?:时间|日期|日)|\b(?:delivery|sending) (?:time|day|schedule)\b",
        r"(?:周|星期)[一二三四五六日天]|每(?:天|月|周)|\d{1,2}[:点时]\d*|"
        r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)days?\b",
    ),
    "sugar": (
        r"(?:甜度|糖度|加糖)|\b(?:sweetness|sugar)\b",
        r"(?:无|不加|不放|不要|少|低|微|半|全|分|加|去)糖|不甜|"
        r"\b(?:(?:low|no|reduced)[ -]sugar|sugar(?:[ -]free)?|unsweetened|sweetened)\b",
    ),
}
_OBJECT_RE = {k: re.compile(v, re.I) for k, v in _OBJECTS.items()}
_FIELD_RE = {k: (re.compile(v, re.I), re.compile(w, re.I)) for k, (v, w) in _FIELDS.items()}
_DELIVERY = re.compile(
    r"发送|发出|发给|送达|推送|投递|寄送|发(?=\s*(?:$|[。.!?\uff01？]))|"
    r"\b(?:send(?:s|ing)?|sent|deliver(?:s|ed|ing|y)?)\b",
    re.I,
)
_TO_SELF = re.compile(r"(?:发送?|推送)给我(?=\s*(?:$|[。.!?\uff01？]))")
_UNCHANGED = re.compile(r"不变|照旧|\bunchanged\b", re.I)
_DISCUSSION = re.compile(r"讨论|谈论|聊到|聊聊|询问|\b(?:discuss|talk about|ask about)\b", re.I)
_PREFERENCES = frozenset({"exercise", "tea", "coffee"})
_SENTENCE_END = re.compile(r"[。\uff01？\uff1b;!?\n]+|(?<=\.)\s+")
_QUOTED = re.compile(r'“[^”]*(?:”|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|"[^"]*(?:"|$)')
_JOIN = re.compile(r"[,，、]|以及|和|\b(?:and|but|because)\b", re.I)
_LIST_JOIN = re.compile(r"以及|和|、|\band\b", re.I)
_CAUSE = re.compile(r"[,，]?\s*(?:因为|\bbecause\b)", re.I)
_DIRECT = re.compile(
    r"我(?:平时|一般|通常|现在|最近|一直|今天|早上|晚上|每(?:天|周)|(?:周|星期)[一二三四五六日天]|"
    r"每(?:周|星期)[一二三四五六日天]|很|特别|比较|也|还|最|常|经常|都|不|会|想|要|习惯|"
    r"喜欢|偏好|爱|偏爱|讨厌|喝|点|选(?:择)?|打|踢|参加|去|固定|坚持|练习|一杯|的){0,8}|"
    r"(?:i|my)(?: (?:also|usually|often|always|never|prefer|enjoy|like|love|hate|drink|go|"
    r"play|playing|table|to|favorite|a|cup|of|my|want|order|choose|black|iced)){0,8}",
    re.I,
)
_EQUIPMENT = re.compile(
    r"馆|场|拍|鞋|服|衣|裤|装备|器材|教练|队服|比赛|网站|"
    r" (?:court|gear|equipment|shoe|racket|shirt|clothing|apparel)s?\b",
    re.I,
)
_PLACE = re.compile(r"在[\w -]{0,24}?(?:馆|店|厅|家|公司|学校|办公室)里?")
_DRINK_ACTION = re.compile(
    r"喜欢|偏爱|偏好|讨厌|爱|习惯|喝|点|选择?|要|\b(?:drink|order|choose|want|prefer|like|love|hate|enjoy|favorite)\b",
    re.I,
)
_DRINK_COMPOUND = re.compile(
    r"(?:机|具|馆|厅|店|屋|坊|壶|杯|桌|设备|采购|合同|工厂|供应商)|"
    r"(?:maker|machine|shop|house|pot|kettle|table|cup|mug|grinder|equipment|supplier|contract)s?\b",
    re.I,
)
_LABEL = re.compile(r"^(?:我的?|对|关于|my |the )+|(?:偏好|要求|设置|习惯| preference[s]?| setting[s]?)$", re.I)
_FILLER = re.compile(r"(?:的|对|有关|关于|使用|中|for|of|in|\s)+$", re.I)
_KV = re.compile(r"^(?:我的|my )([\w -]{2,40}?)(?:是|为|[:：=]| is | are )\s*\S", re.I)
_IDENTIFIER = re.compile(
    r"(?:我的|my )[\w -]{1,30}(?:编号|代号|编码| id| number| code)(?:是|为|[:：=]| is )\s*"
    r"[a-z0-9][a-z0-9._-]{0,63}[。.]?",
    re.I,
)
_RESTART = re.compile(
    r"^(?:今后|以后|从现在起|往后|另外[，,]?请|请(?:记住|记下)|"
    r"from now on\b|going forward\b|(?:please )?remember (?:that |my ))",
    re.I,
)


_PROJECT = re.compile(
    r"^(?:我(?:一直|希望|的|要求|要)?|(?:请|今后|以后|默认|从现在起))*"
    r"(?P<name>[\w-]{1,24}项目)(?:的)?(?=周报|月报|日报|会议纪要|邮件)"
)
# Ambiguity suspends presentation of a field. It never edits a stored fact.
_AMBIGUOUS = re.compile(r"^(?:那|这)(?:个|项|条)(?:周报的?)?(语言|语种|格式)(?:要求|偏好|设置)?$")
_HABIT = re.compile(r"^(?:我(?:平时|一般|习惯|每|常|喜欢)?|每(?:周|星期|天)|(?:周|星期)[一二三四五六日天])")
_OTHER = re.compile(r"(?:以后|今后|默认|每次|我(?:以后|希望)?)(?!(?:我)?的?周报)[一-鿿]{1,6}的(?:周报|月报|日报|邮件)")
_DEPENDENT = re.compile(
    r"(?:以前|过去|之前|原来|曾经|上(?:次|周)|照旧|不再|不要|别|暂时|如果|可能|当时|[?？,，]|"
    r"\b(?:used to|was|previously|if|unless|before|instead|not)\b)",
    re.I,
)
_ACTION = re.compile(r"(?:我|以后|今后|每(?:周|天|星期)|默认|发送|提醒|\b(?:please|my|i|from now on|always)\b)", re.I)
_ELLIPSIS = re.compile(r"(?:以后|今后)(?:都|改|改为|固定在?)*(?:周|星期)[一二三四五六日天](?:发|发送|发出)[。.]?")
_ORDER_CLAIM = re.compile(
    r"我的(?P<subject>[\w-]{2,24}?)(?:的)?按(?:照)?[\w-]{1,16}?"
    r"(?:升序|降序|(?:升序|降序)?(?:排列|排序))[。.]?"
)
_ORDER_FIELD = re.compile(r"我的(?P<subject>[\w-]{2,24}?)(?:的)?(?:排列|排序)(?:要求|规则|偏好|方式)?")
_DISPLAY = re.compile(
    r"(?P<field>[\w-]{2,32}?)(?:一律|统一|默认|固定|都)?(?:使用|采用|用|设为|显示为)\s*(?P<value>[\w%]+)[。.]?"
)


def _ordered_subject(claim: str) -> str:
    if not (match := _ORDER_CLAIM.fullmatch(claim)) or _PROXY.search(claim):
        return ""
    subject = match["subject"]
    return "" if re.search(r"这|那|其他|[的和与或按]", subject) else subject


def _display_field(claim: str) -> tuple[str, str] | None:
    """Accept a literal unit or file format, never a free-text continuation."""
    if not (match := _DISPLAY.fullmatch(claim)):
        return None
    value = match["value"].casefold()
    if value in _UNITS:
        return match["field"], "单位"
    if _FIELD_RE["format"][1].fullmatch(value):
        return match["field"], "格式"
    return None


def clauses(text: str) -> tuple[str, ...]:
    """Split complete sentences and explicit new actions, never an arbitrary suffix."""
    if len(text) > 512:
        return (text,)
    # Keep a contiguous source fragment. A courtesy can stand alone, but
    # the start of a longer sentence ("Thanks for ...") remains meaningful.
    trimmed = (_COURTESY_EDGE.sub("", s.strip()).strip() for s in _SENTENCE.split(text))
    parts: list[str] = []
    for part in trimmed:
        if not part or _COURTESY.fullmatch(part):
            continue
        pair = re.split(r"[,，]", part, maxsplit=1)
        if len(pair) == 2 and pair[1].strip() and _ordered_subject(pair[0].strip()):
            parts.extend(p.strip() for p in pair)
        else:
            parts.append(part)
    return tuple(parts) if 1 <= len(parts) <= 8 else (text.strip(),)


def _attribute(text: str) -> tuple[str, str] | None:
    project = _PROJECT.match(text)
    prefix = ""
    if project:
        prefix = project["name"] + "/"
        text = text[project.end() :]
    objects = [key for key, rx in _OBJECT_RE.items() if rx.search(text)]
    if len(objects) != 1:
        return None
    return prefix + objects[0], _OBJECT_RE[objects[0]].sub("", text)


def target_selectors(target: str) -> tuple[str, ...]:
    """Select only an explicit subject and field. Never infer a target from a value."""
    text = target.casefold().strip(" \t。.?!？\uff01")
    if pending := _AMBIGUOUS.fullmatch(text):
        return ("pending/" + ("format" if pending[1] == "格式" else "language"),)
    if len(text) > 120 or not (text.startswith(("我的", "我对", "my ")) or _PROJECT.match(text)) or _PROXY.search(text):
        return ()
    key = text.removeprefix("我的").removeprefix("my ").strip()
    result = ["label/" + key] if re.fullmatch(r"[\w -]{2,40}", key) else []
    if ordered := _ORDER_FIELD.fullmatch(text):
        result.append(ordered["subject"] + "/sort")
        return tuple(result)
    obj = _attribute(text)
    if obj:
        name, rest = obj
        if re.fullmatch(r"(?:我的|我对|my )? ?(?:的)?(?:偏好|喜好|习惯|preferences?)", rest):
            result.append(name + "/preference")
        for prop, (label, _) in _FIELD_RE.items():
            if not label.search(rest):
                continue
            words = _LABEL.sub("", label.sub("", rest)).strip()
            if not _FILLER.sub("", words):
                result.append(name + "/" + prop)
    return tuple(result)


_TYPO_ZH = r"(?:我)?(?:刚才|前面|之前|上次)?(?:手滑)?(?:打错字|打错|写错字|写错|说错|笔误)了?[，,。:：]\s*"
_TYPO_EN = r"(?:typo|I made a typo|I mistyped)[.,:]\s*"
_ERRATUM = re.compile(r"^(?:" + _TYPO_ZH + "|" + _TYPO_EN + ")", re.I)


def statement_selectors(text: str) -> tuple[str, ...]:
    """Identify directly stated fields of the speaker, excluding quoted examples."""
    if len(text) > 512:
        return ()
    # A correcting prefix does not confer fresh consent. Address the
    # original property even when the speaker stresses its continuity.
    if _ERRATUM.match(text) or "一直" in text or "always been" in text.casefold():
        claim = _ERRATUM.sub("", text, count=1)
        claim = re.sub(r"^(我的[\w -]{2,32}?)一直(?=是|固定)", r"\1", claim)
        claim = re.sub(r"^(my [\w -]{2,32}?) has always been ", r"\1 is ", claim, flags=re.I)
        if fixed := re.fullmatch(r"我的([\w -]{2,32}?)固定(?:用|为|在)([\w -]{1,40})[。.]?", claim):
            claim = "我的" + fixed[1] + "是" + fixed[2]
        if claim != text:
            return tuple(dict.fromkeys((*_statement_fields(text), *_statement_fields(claim))))
    fields = _statement_fields(text)
    if not fields and _USER.match(text) and (cause := _CAUSE.search(text)):
        # A reason may mention somebody else. Only the complete first-person
        # preference before it can restrict use, never authorize a fragment.
        first = _statement_fields(text[: cause.start()].strip())
        if any(key.endswith("/preference") for key in first):
            return first
    if fields or not _USER.match(text) or not _LIST_JOIN.search(text) or _PROXY.search(text):
        return fields
    # A single speaker can enumerate multiple preferences under one verb.
    # There is no independently quotable sibling. Every item must be a
    # simple first-person preference before any may trigger a withdrawal.
    parts = _LIST_JOIN.split(text, maxsplit=3)
    if len(parts) > 3:
        return ()
    speaker = "我" if text.startswith("我") else "I "
    preferences: dict[str, None] = {}
    for part in parts:
        item = part.strip().rstrip("。.")
        if not _USER.match(item):
            item = speaker + item
        obj = _attribute(item)
        if not obj or obj[0] not in _PREFERENCES or not _DIRECT.fullmatch(obj[1].strip()):
            return ()
        preferences[obj[0] + "/preference"] = None
    return tuple(preferences)


def _statement_fields(text: str) -> tuple[str, ...]:
    project = _PROJECT.match(text)
    if _PROXY.search(_TO_SELF.sub("", text)) or (not project and _OTHER.search(text)):
        return ()
    if not (_USER.match(text) or project or _HABIT.match(text)):
        return ()
    if subject := _ordered_subject(text):
        return (subject.casefold() + "/sort",)
    result = []
    if text.startswith("我的") and (display := _display_field(text[2:])):
        field, kind = display
        result.append("label/" + field.casefold().removesuffix(kind) + kind)
    if m := _KV.match(_RESTART.sub("", text).strip()):
        result.append("label/" + m[1].strip().casefold())
    obj = _attribute(text)
    if obj:
        name, rest = obj
        if name in _PREFERENCES:
            if not _direct_preference(text, name):
                return tuple(result)
            result.append(name + "/preference")
        for prop, (label, value) in _FIELD_RE.items():
            if prop == "schedule":
                # Reading or editing a report on a weekday says nothing
                # about delivery. Do not borrow a date from another clause.
                if any(
                    (label.search(part) and not _UNCHANGED.search(part))
                    or (value.search(part) and _DELIVERY.search(part))
                    for part in re.split(r"[,，。\uff1b;!\uff01?？\n]", rest)
                ):
                    result.append(name + "/schedule")
            elif label.search(rest) or value.search(rest):
                if prop == "language" and not label.search(rest) and (discussion := _DISCUSSION.search(text)):
                    # A language used to discuss a document need not be the
                    # language of the document itself.
                    noun = _OBJECT_RE[name.rsplit("/", 1)[-1]]
                    if all(m.start() > discussion.start() for m in noun.finditer(text)):
                        continue
                result.append(name + "/" + prop)
                if "/" in name and prop in ("language", "format"):
                    result.append("pending/" + prop)
    return tuple(result)


def _direct_preference(text: str, name: str) -> bool:
    for match in _OBJECT_RE[name].finditer(text):
        prefix = _RESTART.sub("", text[: match.start()]).strip()
        if _HABIT.match(prefix) and not prefix.startswith("我"):
            prefix = "我" + prefix
        if name == "exercise":
            if prefix.casefold() in ("我的", "my") and not re.match(
                r"(?:的)?(?:偏好|喜好|习惯|爱好|是)| (?:preference|habit)\b", text[match.end() :], re.I
            ):
                continue
            if _DIRECT.fullmatch(prefix) and not _EQUIPMENT.match(text, match.end()):
                return True
            continue
        # A beverage can modify a workplace or an appliance. Require an
        # actual drink or taste choice and look beyond any venue mention.
        tail = text[match.end() :].strip()
        if _DRINK_COMPOUND.match(tail):
            continue
        prefix = _PLACE.sub("", prefix)
        # A taste adjective can occur on either side of the beverage.
        prefix = _FIELD_RE["sugar"][1].sub("", prefix).strip()
        if match[0] in ("喝茶", "点茶"):
            prefix += match[0][0]
        if _DIRECT.fullmatch(prefix) and _DRINK_ACTION.search(prefix):
            return True
        if prefix.casefold() in ("", "我", "我的", "我对", "my") and (
            any(rx.search(tail) for rx in _FIELD_RE["sugar"]) or re.match(r"(?:的)?偏好|preference\b", tail, re.I)
        ):
            return True
    return False


def persistent_selectors(text: str) -> tuple[str, ...]:
    """Look for a speaker's own concepts in a bounded opt-out probe.

    This may veto a source under an existing stop. Never use these fragments
    to grant consent, produce an evidence excerpt or establish a new stop.
    """
    result: dict[str, None] = {}
    # The 513th character distinguishes a long legacy turn from a short
    # one. It must not disable a valid opt-out on a complete opening claim.
    for fragment in _SENTENCE_END.split(_QUOTED.sub("\ufffc", text[:513])):
        sentence = fragment.strip()
        if not (_USER.match(sentence) or _PROJECT.match(sentence)):
            continue
        speaker = "我" if sentence.startswith("我") else "I "
        inherit = False
        for index, part in enumerate(_JOIN.split(sentence)):
            item = part.strip().rstrip(".")
            if index and not _USER.match(item):
                if not inherit:
                    break
                if (obj := _attribute(item)) and not obj[1].strip():
                    item = ("喜欢" if speaker == "我" else "like ") + item
                item = speaker + item.removeprefix("但")
            fields = _statement_fields(item)
            if not fields:
                break
            inherit = False
            for field in fields:
                name = field.split("/", 1)[0]
                if name in _PREFERENCES:
                    inherit = True
                if name not in ("label", "pending"):
                    result[field] = None
    return tuple(result)


def names_field(aspect: str, quote: str, assertion: str) -> bool:
    """Only a recognized label for the authorized clause may be non-verbatim."""
    if display := _display_field(quote):
        field, kind = display
        if aspect in (kind, field.removesuffix(kind) + kind):
            return True
    fields = statement_selectors(assertion if _ELLIPSIS.fullmatch(quote) else quote)
    for key in fields:
        name, prop = key.rsplit("/", 1)
        if name in ("label", "pending"):
            continue
        if name in ("coffee", "tea") and aspect.casefold() in ("饮品", "饮料", "drink", "beverage"):
            return True
        if prop == "preference" and name in _PREFERENCES and _OBJECT_RE[name].fullmatch(aspect):
            return True
        if prop in _FIELD_RE and (aspect.casefold() == prop or _FIELD_RE[prop][0].fullmatch(aspect)):
            return True
    return False


def standalone(text: str) -> bool:
    """A separate, self-contained instruction may survive a sibling withdrawal."""
    if not 3 <= len(text) <= 200 or _DEPENDENT.search(text):
        return False
    labels = _statement_fields(text)
    if labels and _IDENTIFIER.fullmatch(_RESTART.sub("", text).strip()):
        return True
    fields = [s for s in labels if not s.startswith(("label/", "pending/"))]
    return bool(fields) and bool(
        _RESTART.match(text) or _ACTION.search(text) or _PROJECT.match(text) or _HABIT.match(text)
    )


def signature(quote: str) -> str:
    return hashlib.sha256(quote.strip().rstrip("。.").encode()).hexdigest()


def shared_topic(target: str, part: str) -> str:
    """Bind an omitted subject only to a narrow, independently supported property."""
    if (subject := _ordered_subject(target)) and (display := _display_field(part)):
        field, _ = display
        if (
            len(field) <= 8
            and not _PROXY.search(part)
            and not re.search(r"[我他她它这那的和或]|排序|排列|升序|降序", field)
        ):
            return subject
    project = _PROJECT.match(target)
    if not project or not _ELLIPSIS.fullmatch(part):
        return ""
    rest = target[project.end() :]
    m = re.fullmatch(r"(周报|月报|日报)(?:的)?(?:语言|语种|格式)(?:要求|偏好)?", rest)
    return project["name"] + m[1] if m else ""


def _content(text: str) -> str:
    """Compare first-person quotes with their third-person owner attribution."""
    text = _RESTART.sub("", text.strip()).strip().rstrip("。.").casefold()
    text = re.sub(r"^(?:我(?:希望|要求|偏好|的)?|请|i (?:want |prefer )?|my |please )", "", text)
    return _RESTART.sub("", text).strip()


def _predicate(text: str) -> list[str]:
    """Keep ordered words, numbers and modifiers after moving the known subject."""
    text = _content(text)
    text = re.sub(r"(?:固定在?|在)(?=(?:周|星期)[一二三四五六日天])", "", text)
    text = re.sub(r"((?:周|星期)[一二三四五六日天])发(?:出)?$", r"\1发送", text)
    text = re.sub(r"^(drink|play|like|love|enjoy)s?\b(?: my\b)?", r"\1", text)
    return re.findall(r"[a-z]+|\d+|[^\s]", text)


def grounded(quote: str, assertion: str, topic_hash: str | None = None) -> bool:
    """Do not let a valid fragment authorize a claim about its hidden sibling."""
    subject = re.sub(
        r"^(?:用户(?:希望|偏好|要求|的|想要|需要)?|(?:the )?user(?:'s| prefers| requests| wants)?)",
        "",
        assertion,
        flags=re.I,
    )
    if topic_hash:
        if _display_field(quote):
            tail = quote.strip().rstrip("。.")
            claim = subject.strip().rstrip("。.")
            return claim.endswith(tail) and signature(claim.removesuffix(tail)) == topic_hash
        m = re.match(r"^[\w-]{1,24}项目(?:周报|月报|日报)", subject)
        return bool(m and signature(m[0]) == topic_hash and signature(subject[m.end() :]) == signature(quote))
    if not standalone(quote) or (subject != assertion and re.match(r"^(?:我|i |my )", subject.strip(), re.I)):
        return False
    if _content(subject) == _content(quote):
        return True

    source = _attribute(quote)
    proposed = _attribute(subject)
    if not source or not proposed or source[0] != proposed[0]:
        return False
    noun = _OBJECT_RE[source[0].rsplit("/", 1)[-1]]
    if noun.findall(quote.casefold()) != noun.findall(subject.casefold()):
        return False
    # A set of words loses both direction ("Thursday to Friday") and
    # negative or restrictive terms. Preserve the complete predicate; only
    # wrappers and the position of a verified object may vary.
    return _predicate(source[1]) == _predicate(proposed[1])


def literal_erratum(before: str, after: str, previous: Candidate, current: Candidate) -> bool:
    """Match two complete declarations. Model labels cannot supply the correction."""
    old, new = previous.payload.get("value"), current.payload.get("value")
    if (
        not isinstance(old, str)
        or not isinstance(new, str)
        or old.casefold() == new.casefold()
        or not all(re.fullmatch(r"[\w -]{1,40}", v) for v in (old, new))
        or _PROXY.search(before)
        or _PROXY.search(after)
    ):
        return False
    first = before.rstrip("。.")
    if first.startswith("我的"):
        decl = re.fullmatch(r"我的([\w -]{2,32}?)(是|固定在|固定用|固定为)" + re.escape(old), first)
        if not decl:
            return False
        label, verb = decl.groups()
        if label != current.payload.get("aspect") and (verb == "是" or label != current.payload.get("scope")):
            return False
        corrected = f"我的{label}一直{verb}{new}"
        prefix = _TYPO_ZH
    else:
        label = current.payload.get("aspect")
        if not isinstance(label, str) or not re.fullmatch(r"[\w -]{2,32}", label) or first != f"My {label} is {old}":
            return False
        corrected = f"My {label} has always been {new}"
        prefix = _TYPO_EN
    return bool(
        re.fullmatch(prefix + re.escape(corrected) + r"[。.]?", after, re.I)
        and previous.verbatim_quote.rstrip("。.") == first
        and previous.assertion.rstrip("。.") in (first, first.replace("我的", "用户的", 1))
        and current.verbatim_quote.rstrip("。.").casefold() == corrected.casefold()
        and current.assertion.rstrip("。.").casefold()
        in (corrected.casefold(), corrected.replace("我的", "用户的", 1).casefold())
    )
