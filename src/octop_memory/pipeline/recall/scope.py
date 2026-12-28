"""Check explicit scope and requested properties in user-visible prompt evidence."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from octop_memory.domain.alias import normalize_alias
from octop_memory.pipeline.recall.names import project_hint
from octop_memory.pipeline.recall.parser import split_interface

# A number in an order, ticket, endpoint or release is part of its identity.
# Deliberately exclude ordinary quantities, calendar dates and natural-language
# comparisons. Entity names already consumed by the router are absent here.
_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_.-])(?:[a-z][a-z0-9_]*-\d+|"
    r"(?:v\d+(?:\.\d+){1,3}|\d+(?:\.\d+){2,3})"
    r"(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?(?:\+[a-z0-9]+(?:[.-][a-z0-9]+)*)?)"
    r"(?![a-z0-9_-]|\.\d)"
)
_LABELLED_NUMBER = re.compile(
    r"(?:(?P<port>(?<![a-z0-9_])port|端口(?:号)?)|(?<![a-z0-9_])(?:issue|pr|ticket)\s*#?|#|工单(?:号)?)"
    r"\s*(?:是|为|is\b)?\s*[:=]?\s*(?P<number>\d+)(?![a-z0-9])"
)


def identifiers(text: str) -> set[str]:
    """Literal mention keys. Do not treat 80, 8080 and ABC-80 as interchangeable."""
    normalized = normalize_alias(text)
    values = {
        key.removeprefix("v") if key.startswith("v") and "." in key else key for key in _IDENTIFIER.findall(normalized)
    }
    for match in _LABELLED_NUMBER.finditer(normalized):
        values.add(("port:" if match["port"] else "#") + match["number"])
    return values


def identifier_terms(keys: set[str]) -> tuple[str, ...]:
    """Project required literals to index spellings, including both release forms."""
    words: dict[str, None] = {}
    for key in sorted(keys):
        literal = key.removeprefix("port:").removeprefix("#")
        words[literal] = None
        if "." in literal:
            words[f"v{literal}"] = None
    return tuple(words)


# A product token can be present before a host has created an Entity for
# it. Do not substitute the closest known project's facts just because
# they have a similar field. Avoid treating ordinary capitalized words
# (dates, sentence starts, personal names) as product identifiers.
_PRODUCT = re.compile(
    r"(?<![a-zA-Z0-9_])(?:"
    r"(?i:(?:using|does|for|in|on|with|from|our|the)\s+)[A-Za-z][a-z]+[A-Z][A-Za-z0-9]+|"
    r"^[A-Z][a-z]+[A-Z][A-Za-z0-9]+(?=\s*[㐀-鿿:：])|"
    r"(?i:project\s+)[A-Z][a-zA-Z0-9-]+|"
    r"[A-Z][a-zA-Z0-9-]+(?=\s*(?:的?\s*(?:预发|生产|测试|开发|正式)环境|\s+(?i:portal|app|website|service)\b)))"
    r"(?![a-zA-Z0-9_])"
)
_NAMED_PROJECT = re.compile(r"(?:^|[，、\s])(?:请问|关于|对于)?([㐀-鿿]{2,6})项目")
_GENERIC_PROJECTS = {
    "这个",
    "那个",
    "我们",
    "当前",
    "上次",
    "上个",
    "其他",
    "我的",
    "所有",
    "这些",
    "哪些",
    "之前的",
}

# Unresolved names are significant in workplace lookups. Restrict title-case
# and unsegmented Han guesses to strong syntax and a specific business field.
_WORK_ITEM = re.compile(
    r"\b(?:invoices?|receipts?|backups?|logs?|log files?|reports?|attachments?|uploads?|tasks?|"
    r"tickets?|requests?|deployments?|releases?|alerts?|accounts?|vendors?|budgets?|servers?|"
    r"loading (?:bays?|docks?)|warehouses?|gateways?|"
    r"orders?|support|downloads?|badges?|billing|dashboards?|storage|access|maintenance)\b",
    re.I,
)
_WORK_NAME = re.compile(r"(?i:\b(?:does|can|for|in|at|from|using|on)\s+)([A-Z][a-zA-Z0-9-]{2,})\b")
_CALENDAR_WORDS = frozenset(
    [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
    ]
)
_HAN_OWNER = re.compile(
    r"^(?:请问|关于)?([㐀-鿿]{2,6})的(?=日志|备份|月报|周报|附件|工单|值班|客服|技术支持|生产环境|预发环境)"
)
_DESCRIPTIONS = {
    "系统",
    "应用",
    "运维",
    "服务",
    "生产",
    "测试",
    "开发",
    "预发",
    "线上",
    "运行",
    "之前",
    "昨天",
    "今天",
    "最近",
    "现在",
    "上周",
    "上月",
}

_ENVIRONMENTS = (
    re.compile(r"预发布?环境|预发(?!布)|\b(?:staging|pre-?prod(?:uction)?)\b", re.I),
    re.compile(r"生产环境|正式环境|线上环境|(?<!pre-)\bprod(?:uction)?\b", re.I),
    re.compile(r"测试环境|\b(?:test|qa) env(?:ironment)?\b", re.I),
    re.compile(r"开发环境|\bdev(?:elopment)? env(?:ironment)?\b", re.I),
)


# An address may be a physical location or a network endpoint. Require a
# locative statement, address label or recognizable value. "How to address
# an issue" and questions about changing addresses are not value lookups.
_ADDRESS_REQUEST = re.compile(
    r"\b(?:the|my|your|its|our|shipping|postal|delivery|mailing|ip|street|billing) address"
    r"(?=\s+(?:of|for|at|on|to)\b|[?.! ]*$)|(?<!邮箱)(?<!邮件)地址\s*(?:是|为|呢|在哪|[?？]?$)",
    re.I,
)
_ADDRESS_VALUE = re.compile(
    r"\b(?:address(?:es)?|location|located|street|avenue|road|boulevard|lane|highway)\b"
    r"|\b\d+\s+[\w.' -]{1,48}\s+(?:st|ave|rd|blvd|ln|dr|hwy|drive|way)\b"
    r"|(?:https?|sftp|ftp|s3)://|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|[\w-]+(?:\.[\w-]+)*\.(?:org|com|net|io|cn|edu|gov|dev|app|internal|local)\b|地址|位于|坐落|[路街巷道]\s*\d+\s*号|网址|域名",
    re.I,
)


# Avoid treating a question about an unknown property as an overview of
# its owner. A value (currency or physical units) can stand in for a label.
_PROPERTY_HINTS = (
    (_ADDRESS_REQUEST, _ADDRESS_VALUE),
    (
        re.compile(r"\bbudgets?\b|预算|经费", re.I),
        re.compile(r"\bbudgets?\b|allocat|[$¥￥€£]|\d\s*(?:元|万|USD)|预算|经费|拨款", re.I),
    ),
    (
        re.compile(r"\b(?:height|width)\b|\bhow (?:high|tall|wide)\b|高度|宽度|多高|多宽", re.I),
        re.compile(
            r"\b(?:height|width|high|tall|wide|low|short|narrow|feet|foot|inches|met(?:er|re)s?)\b|\d\s*(?:cm|mm|ft|m\b|米|厘米|英尺|%)|宽|高",
            re.I,
        ),
    ),
    (
        re.compile(
            r"\bwho (?:can |will |should |must |is allowed to )?(?:approve|sign off|authorize)|"
            r"谁.{0,6}(?:审批|签批|签字)",
            re.I,
        ),
        re.compile(
            r"\b(?:approv\w*|authoriz\w*|sign[- ]?off|sign\w*|review\w*)\b|审批|批准|签[字名批署]|审核|授权",
            re.I,
        ),
    ),
    (
        re.compile(r"赔偿|赔付|补偿|\bcompensation\b", re.I),
        re.compile(r"赔偿|赔付|补偿|[$¥￥€£]|\b(?:compensat\w*|refund\w*|reimburs\w*)\b", re.I),
    ),
)


# Only a declared application can impose an activity boundary. A comparison
# or a cross-application task can mention both activities in the request.
_COMMERCE = re.compile(
    r"\b(?:shopping|e-?commerce|shop|storefront|checkout|carts?|wish ?lists?|purchase[ds]?|"
    r"shipping|shipments?|delivery address|(?:pending|recent|last|my|the) orders?|order #\d+|"
    r"products?|invoices?|refunds?)\b|商城|电商|购物|订单|发货|配送|退款",
    re.I,
)
_COMMUNITY = re.compile(
    r"\b(?:forum|community|discussion board|social network|re-?post|submissions?|upvotes?|downvotes?|"
    r"(?:edit|create|this|my|your) (?:a )?post|(?:my|your|first|the) repl(?:y|ies))\b|论坛|社区|帖子|发帖|回帖|转发",
    re.I,
)


def _conflict(query: str) -> tuple[re.Pattern[str], re.Pattern[str]] | None:
    header, body = split_interface(query)
    if header:
        for context, unrelated in ((_COMMERCE, _COMMUNITY), (_COMMUNITY, _COMMERCE)):
            if context.search(header) and not unrelated.search(header) and not unrelated.search(body):
                return context, unrelated
    return None


def _environments(text: str) -> set[int]:
    return {i for i, pattern in enumerate(_ENVIRONMENTS) if pattern.search(text)}


# Relative vector scores cannot distinguish two appointments with different
# doctors. Require a competing value in the same slot, not a missing word.
_MULTI = re.compile(
    r"[,;\uff1b，、/]|\b(?:and|or|both|than|either|versus|vs|between|compare[ds]?|with|including|alongside)\b"
    r"|和|或|以及|比较|对比|同时|分别",
    re.I,
)
_TITLED = re.compile(
    r"(?<!\w)(?i:(dr|mr|ms|mrs|prof|doctor|professor|at|as))\.?\s+(?:(?i:an?)\s+)?"
    r"([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,3})\b"
)
_MEASURED = re.compile(r"\b(\d+(?:\.\d+)?)\s*[-\u2010\u2013]\s*([a-z]+)\s+([a-z]+)\b", re.I)


def competing_target(query: str, assertions: Sequence[str]) -> bool:
    """Abstain on a single unresolved target contradicted by the displayed set."""
    if not assertions or len(query) > 512 or _MULTI.search(query):
        return False
    measurements = _MEASURED.findall(query.casefold())
    names = _TITLED.findall(query)
    if len(measurements) + len(names) != 1:
        return False
    # Do not reject a transliteration or a translated qualifier.
    if any(re.search(r"[^\W\d_a-zA-Z\u00c0-\u024f]", a) for a in assertions):
        return False
    if measurements:
        number, unit, noun = measurements[0]
        # Another expression of the requested quantity could be a match.
        requested = Decimal(number)
        if any(Decimal(n) == requested for a in assertions for n in re.findall(r"\d+(?:\.\d+)?", a)):
            return False
        return any((u, obj) == (unit, noun) for a in assertions for _, u, obj in _MEASURED.findall(a.casefold()))
    slot, name = names[0]
    slot, parts = slot.casefold(), name.casefold().split()
    if slot in {"at", "as"} and not re.search(r"\b(?:i|my|we|our)\b", query, re.I):
        return False
    if slot == "as":
        if len(parts) < 2:
            return False
        parts = parts[-1:]
    if _CALENDAR_WORDS.intersection(parts) or any(part in a.casefold() for a in assertions for part in parts):
        return False
    return any(
        slot == other.casefold() and not _CALENDAR_WORDS.intersection(value.casefold().split())
        for a in assertions
        for other, value in _TITLED.findall(a)
    )


@dataclass(frozen=True)
class PromptScope:
    """Exact constraints apply equally to lexical and vector prompt hits."""

    handles: set[str]
    products: tuple[str, ...]
    environments: set[int]
    properties: tuple[re.Pattern[str], ...]
    conflict: tuple[re.Pattern[str], re.Pattern[str]] | None

    @classmethod
    def parse(cls, query: str, topic: str) -> PromptScope:
        # The router removed resolved entity names from the normalized topic.
        # Aliases stay usable even when absent from the displayed assertion.
        query = " ".join(query.split())
        names = {normalize_alias(m[0].split()[-1]) for m in _PRODUCT.finditer(query)}
        if hint := project_hint(query):
            names.add(hint)
        if _WORK_ITEM.search(query):
            names.update(m[1].lower() for m in _WORK_NAME.finditer(query) if m[1].lower() not in _CALENDAR_WORDS)
        if match := _HAN_OWNER.search(query):
            owner = match[1]
            if (
                owner not in _GENERIC_PROJECTS
                and owner not in _DESCRIPTIONS
                and not owner.endswith(("环境", "系统", "服务", "平台", "时候", "期间"))
            ):
                names.add(owner)
        names.update(
            name
            for name in _NAMED_PROJECT.findall(query)
            if name not in _GENERIC_PROJECTS and not name.endswith(("那个", "这个", "哪个", "的", "这些", "那些"))
        )
        products = tuple(name for name in sorted(names) if name in topic)
        properties = tuple(value for ask, value in _PROPERTY_HINTS if ask.search(topic))
        return cls(
            identifiers(topic),
            products,
            _environments(topic),
            properties,
            _conflict(query),
        )

    def permits(self, text: str) -> bool:
        # Questions comparing two handles may require separate facts.
        if self.handles and self.handles.isdisjoint(identifiers(text)):
            return False
        if self.products:
            normalized = normalize_alias(text)
            if not any(
                re.search(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])", normalized) for name in self.products
            ):
                return False
        if self.properties and not any(prop.search(text) for prop in self.properties):
            return False
        if self.conflict:
            context, unrelated = self.conflict
            if unrelated.search(text) and not context.search(text):
                return False
        if self.environments:
            other = _environments(text)
            if other and self.environments.isdisjoint(other):
                return False
        return True
