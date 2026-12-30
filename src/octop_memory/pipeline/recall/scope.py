"""Check explicit scope and requested properties in user-visible prompt evidence."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.identity import GENERIC_USER_NAMES, HUMAN_TYPES
from octop_memory.pipeline.recall.names import mentions, project_hint
from octop_memory.pipeline.recall.parser import split_interface
from octop_memory.types import Entity

# A number in an order, ticket, endpoint or release is part of its identity.
# Deliberately exclude ordinary quantities, calendar dates and natural-language
# comparisons. At least one digit after the separator distinguishes codes
# such as AB-CD12 from ordinary hyphenated words.
_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_.-])(?:[a-z][a-z0-9_]*-(?=[a-z0-9_-]*\d)[a-z0-9_]+(?:-[a-z0-9_]+)*|"
    r"(?:v\d+(?:\.\d+){1,3}|\d+(?:\.\d+){2,3})"
    r"(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?(?:\+[a-z0-9]+(?:[.-][a-z0-9]+)*)?)"
    r"(?![a-z0-9_-]|\.\d)"
)
_LABELLED_NUMBER = re.compile(
    r"(?:(?P<port>(?<![a-z0-9_])port|端口(?:号)?)|(?<![a-z0-9_])(?:issue|pr|ticket)\s*#?|#|工单(?:号)?)"
    r"\s*(?:是|为|is\b)?\s*[:=]?\s*(?P<number>\d+)(?![a-z0-9])"
)
_DOTTED_DATE = re.compile(r"(?:19|20)\d{2}\.(?:0?[1-9]|1[0-2])\.(?:0?[1-9]|[12]\d|3[01])")
_RELEASE_LABEL = re.compile(r"(?:\bversion|\brelease|版本(?:号)?)\s*[:=]?\s*$")
_IPV4 = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")
_LETTER_CODE = re.compile(r"(?<![a-z0-9_.-])([a-z]{2,})-[a-z](?![a-z0-9_-])")
_LETTER_LABEL = re.compile(
    r"(?i:\b(?:bookings?|reservations?|flights?|outbound|return|orders?|tickets?|shipments?|invoices?)\b"
    r"(?:\s+(?:id|number|no\.?))?|(?:订单|预订|预定|航班|工单|运单|发票)(?:编号|号)?)"
    r"\s*[:=#]?\s*([A-Z]{2,})-[A-Z](?![a-zA-Z0-9_-])"
)
_ACCOUNT_LABEL = re.compile(
    r"(?:(?<![a-z0-9_])(?:user|customer|account|member)[ _-]*id\b|(?:用户|客户|会员)\s*(?:id|编号))"
    r"\s*(?:是|为|is\b)?\s*[:=#]?\s*((?=[a-z0-9_-]*\d)[a-z0-9]+(?:[_-][a-z0-9]+)*)(?![a-z0-9_-])"
)


def identifiers(text: str, *, related: Collection[str] = ()) -> set[str]:
    """Literal mention keys. Do not treat 80, 8080 and ABC-80 as interchangeable."""
    normalized = normalize_alias(text)
    values = set()
    for match in _IDENTIFIER.finditer(normalized):
        key = match[0]
        # A calendar version needs an explicit "v" or release label.
        if _DOTTED_DATE.fullmatch(key) and not _RELEASE_LABEL.search(
            normalized, max(0, match.start() - 24), match.start()
        ):
            continue
        values.add(key.removeprefix("v") if "." in key else key)
    for match in _LABELLED_NUMBER.finditer(normalized):
        values.add(("port:" if match["port"] else "#") + match["number"])
    # An unlabelled all-letter token is ambiguous. Require an uppercase
    # business reference first. Its prefix can then identify a comparison
    # or a competing ID in a fact even if the label was not repeated.
    if _LETTER_CODE.search(normalized):
        prefixes = {m[1].lower() for m in _LETTER_LABEL.finditer(unicodedata.normalize("NFKC", text))}
        prefixes.update(key.partition("-")[0] for key in related if "-" in key)
        values.update(m[0] for m in _LETTER_CODE.finditer(normalized) if m[1] in prefixes)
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


def _handle_kind(key: str) -> str:
    if key.startswith("port:"):
        return "port"
    if key.startswith("#"):
        return "number"
    if _IPV4.fullmatch(key):
        return "address"
    return "version" if key[0].isdigit() else "code"


def _prompt_handles(query: str, topic: str, account_ids: frozenset[str]) -> tuple[set[str], frozenset[str]]:
    """Separate literals needed for search from IDs supplied by a resolved owner."""
    requested = identifiers(query)
    # An account can have exactly the same spelling convention as an order.
    # In a combined lookup it qualifies the order, not a second search target.
    if requested - account_ids:
        requested.difference_update(account_ids)
    remaining = requested & identifiers(topic, related=requested) if requested else set()
    if remaining == requested:
        return requested, frozenset()
    # A topic called "Port" can consume the label while leaving "8088"
    # unbound. Only relax the requirement if the number also disappeared.
    numbers = set(re.findall(r"(?<![a-z0-9_])\d+(?![a-z0-9_])", topic))
    remaining.update(key for key in requested if key.removeprefix("port:").removeprefix("#") in numbers)
    # When comparing a known label with an unresolved ID, search both.
    kinds = {_handle_kind(key) for key in remaining}
    handles = {key for key in requested if _handle_kind(key) in kinds}
    return handles, frozenset(requested - handles)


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
# A single letter or Han character has no scope on its own. Match the
# complete project label at a clause boundary, including comparisons.
_PROJECT_LABEL = re.compile(
    r"(?:^|[，,。、\s和与及])(?:请问|关于|对于|对比|比较|继续|查看|切换到|(?:能否|可否)?升级)?"
    r"(?:[这本上下]周|今天|昨天|明天)?(?:([㐀-鿿a-z])[和与、])?([㐀-鿿]{1,6}?|[a-z])项目"
)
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
    r"^(?:请问|关于|对于|比较|对比)?([㐀-鿿]{2,6}?)(?:项目)?"
    r"(?:(?:和|与|、)([㐀-鿿]{2,6}?)(?:项目)?)?"
    r"(?=的(?:日志|备份|月报|周报|附件|工单|值班|客服|技术支持|生产环境|预发环境)"
    r"|(?:的|(?:这次|此次|本次|本期|这期)的?)(?:到底)?(?:需要|要)?"
    r"(?:交付(?:什么|哪些|清单|范围|日期|内容|物)|发版(?:日期|时间|计划|节奏)|验收(?:日期|标准|清单)))"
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
    "本周",
    "本月",
    "下周",
    "下月",
    "目前",
    "这次",
    "此次",
    "本次",
    "本期",
    "这期",
    "团队",
    "项目组",
    "客户",
}


def _project_labels(text: str) -> frozenset[str]:
    if "项目" not in text:
        return frozenset()
    return frozenset(
        name + "项目"
        for m in _PROJECT_LABEL.finditer(text)
        for name in m.groups()
        if name
        and name not in _GENERIC_PROJECTS
        and (len(name) > 1 or name not in "本该此某各每多单跨全新老旧大小主子个些的你我他她按从在给对为看查做有无分")
    )


def _mentions_product(text: str, name: str) -> bool:
    if not re.search(r"(?<![a-z0-9_-])" + re.escape(name) + r"(?![a-z0-9_-])", text):
        return False
    # Han text has no reliable word boundary. When the assertion itself
    # names a workplace owner, avoid matching a fragment of a longer name.
    owners = _HAN_OWNER.search(text)
    return not owners or name not in owners[0] or name in owners.groups()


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


# A current-state question can be followed by a separate check on a
# previous reference. The two answers need not repeat the old identifier.
_TRANSFER_FIELDS = (
    re.compile(r"存放|改放|放(?:在|到|哪|入|置|何处)|保管|寄存|储存|\b(?:store[ds]?|storage|keep|kept|put)\b"),
    re.compile(r"取件|领取|取货|自取|取回|(?:哪里|哪儿|何处)取|\b(?:pick(?:ed)?[ -]?up|collect(?:ed|ion)?)\b"),
    re.compile(r"交付|交接|配送|寄送|送达|\b(?:deliver(?:ed|y)?|hand[ -]?off|shipp(?:ed|ing))\b"),
)
_LOCATION_CHANGE = re.compile(
    r"(?:(?:改放|改存|改到|改在|改至|移到|移至|搬到|迁至)\s*|"
    r"\b(?:(?:moved|relocated) to|now (?:stored|kept|picked up|delivered) (?:in|at|to|from)) )"
    r"(?P<destination>[\w-]{2,}|[a-z])"
)
_LOCATION_FIELD = re.compile(
    r"(?:地点|位置|地址|站点|点|柜位|location|point|station|counter|desk|locker)"
    r"(?:\s*(?:已|现已|已经|has|was|has been))?"
)
_TRANSFER_CHANGES = (
    (
        re.compile(r"哪里|哪儿|何处|位置|地点|\b(?:where|location)\b"),
        _LOCATION_CHANGE,
    ),
    (
        re.compile(r"怎么|如何|方式|\b(?:how|method)\b"),
        re.compile(
            r"(?:改由|改用|改为|改成|换成)\s*[\w-]{2,}|\b(?:switched to|now (?:delivered|stored|shipped) by) \w+"
        ),
    ),
)
_UNSUPPORTED_CHANGE = re.compile(
    r"\?|未定|待定|计划|准备|打算|如果|之前|曾经|以前|原来|"
    r"(?:没有|没|不要?|别|未|将要?|拟|应该|建议|需要|请)(?:改|移|搬)|"
    r"(?:日期|时间|时段|期限).{0,6}(?:改|移)|(?:改到|改为)(?:[上下本]?(?:周|星期)|\d+[:月日号])|"
    r"\b(?:date|time|deadline|day) (?:was |is )?(?:moved|switched)\b|"
    r"\b(?:not|never|formerly|previously|if|might|could|would|will|plans?|proposed|no longer|used to)\b|n't\b"
)
_REFERENCE_STATUS = re.compile(
    r"撤销|撤回|撤掉|作废|废止|取消|停用|失效|"
    r"(?:不再|停止|禁止|不能再|继续|仍然?|可以继续)(?:使用|有效|可用|适用|沿用)|"
    r"\b(?:retired|revoked|withdrawn|cancelled|canceled|deactivated|expired|discontinued|invalidated|"
    r"do not use|(?:remains?|still|no longer) (?:valid|active|accepted|available|in use|used))\b"
)
_UNCONFIRMED_STATUS = re.compile(
    r"\?|计划|准备|拟|将要?|如果|可能|尚未|没有|未(?:被)?(?:撤|停|失效)|"
    r"\b(?:if|may|might|could|would|will|plans?|proposed|scheduled|not (?:been )?retired)\b"
)


@dataclass(frozen=True)
class _CurrentTransfer:
    owner: str
    label: str
    reference_owner: str
    reference: str
    activity: re.Pattern[str]
    change: re.Pattern[str]

    def permits(self, text: str, scope_key: str | None) -> bool:
        if scope_key not in (self.owner, self.reference_owner):
            return False
        normalized = normalize_alias(text)
        if _ACCOUNT_LABEL.search(normalized):
            return False
        visible = identifiers(text, related=(self.reference,))
        clauses = re.split(r"[。.,;!]", normalized)
        if scope_key == self.reference_owner:
            return visible == {self.reference} and any(
                self.reference in clause and _REFERENCE_STATUS.search(clause) and not _UNCONFIRMED_STATUS.search(clause)
                for clause in clauses
            )
        # A new location can itself be a code. Only admit one replacement
        # in the old code family, directly assigned to this subject's location.
        if visible:
            if self.change is not _LOCATION_CHANGE or len(visible) != 1 or self.reference in visible:
                return False
            (destination,) = visible
            if destination.partition("-")[0] != self.reference.partition("-")[0]:
                return False
        for clause in clauses:
            activity, change = self.activity.search(clause), self.change.search(clause)
            if not activity or not change or _UNSUPPORTED_CHANGE.search(clause):
                continue
            if visible:
                if change["destination"] not in visible:
                    continue
                if not _LOCATION_FIELD.fullmatch(clause[activity.end() : change.start()].strip()):
                    continue
                if re.fullmatch(
                    r"(?:目前|现在|当前|the |our |my )?" + re.escape(self.label) + r"(?:的|['\u2019]s)?",
                    clause[: activity.start()].strip(),
                ):
                    return True
            elif mentions(clause, {self.label}):
                return True
        return False


def _current_transfer(
    query: str,
    labels: Mapping[str, str] | None,
    code_owners: set[str] | None,
    reference: str,
    get_entity: Callable[[str], Entity | None] | None,
) -> _CurrentTransfer | None:
    if not get_entity or not labels or len(labels) != 2 or not code_owners or len(code_owners) != 1:
        return None
    first, _, rest = query.partition("?")
    second, end, tail = rest.partition("?")
    (reference_owner,) = code_owners
    if not end or tail or identifiers(first) or normalize_alias(labels[reference_owner]) not in second:
        return None
    if not re.search(r"现在|目前|如今|当前|最新|\b(?:now|current(?:ly)?|latest)\b", first):
        return None
    if not re.search(r"还(?:能|可|有效)|仍然|继续|沿用|照旧|\b(?:still|continue|keep using)\b", second):
        return None
    (owner,) = labels.keys() - code_owners
    label = normalize_alias(labels[owner])
    activity = next((pattern for pattern in _TRANSFER_FIELDS if pattern.search(first)), None)
    change = next((answer for ask, answer in _TRANSFER_CHANGES if ask.search(first)), None)
    if not activity or not change or label not in first or label in GENERIC_USER_NAMES:
        return None
    for eid in (owner, reference_owner):
        entity = get_entity(eid)
        if entity is None or entity.entity_type in HUMAN_TYPES or entity.is_owner:
            return None
    return _CurrentTransfer(owner, label, reference_owner, reference, activity, change)


@dataclass(frozen=True)
class PromptScope:
    """Exact constraints apply equally to lexical and vector prompt hits."""

    handles: set[str]
    products: tuple[str, ...]
    environments: set[int]
    properties: tuple[re.Pattern[str], ...]
    conflict: tuple[re.Pattern[str], re.Pattern[str]] | None
    routed_handles: frozenset[str] = frozenset()
    account_ids: frozenset[str] = frozenset()
    handle_owners: dict[str, set[str]] = field(default_factory=dict)
    short_projects: frozenset[str] = frozenset()
    project_owners: frozenset[str] = frozenset()
    current_transfer: _CurrentTransfer | None = None

    @classmethod
    def parse(
        cls,
        query: str,
        topic: str,
        resolved_labels: Mapping[str, str] | None = None,
        get_entity: Callable[[str], Entity | None] | None = None,
    ) -> PromptScope:
        # The router removed resolved entity names from the normalized topic.
        # Aliases stay usable even when absent from the displayed assertion.
        query = " ".join(query.split())
        normalized = normalize_alias(query)
        projects = _project_labels(normalized)
        # Only a one-character name needs an explicit project suffix.
        # Preserve the existing shorthand rules for longer names.
        if not any(len(label.removesuffix("项目")) == 1 for label in projects):
            projects = frozenset()
        project_owners = frozenset(
            k for k, v in (resolved_labels or {}).items() if projects and normalize_alias(v) in projects
        )
        names = {normalize_alias(m[0].split()[-1]) for m in _PRODUCT.finditer(query)}
        if _WORK_ITEM.search(query):
            names.update(m[1].lower() for m in _WORK_NAME.finditer(query) if m[1].lower() not in _CALENDAR_WORDS)
        owners = None if projects else _HAN_OWNER.search(query)
        if owners:
            names.update(
                owner
                for owner in owners.groups()
                if owner
                and owner not in _DESCRIPTIONS
                and not owner.endswith(("环境", "系统", "服务", "平台", "时候", "期间", "项目", "仓库"))
            )
        if projects:
            if not project_owners:
                names.update(projects)
        elif not owners or not owners[2]:
            if hint := project_hint(query):
                names.add(hint)
            names.update(_NAMED_PROJECT.findall(query))
        products = tuple(
            name
            for name in sorted(names)
            if (name in topic or name in projects)
            and name not in _GENERIC_PROJECTS
            and not name.endswith(("那个", "这个", "哪个", "的", "这些", "那些"))
            and not identifiers(name)
        )
        properties = tuple(value for ask, value in _PROPERTY_HINTS if ask.search(topic))
        account_ids = frozenset(_ACCOUNT_LABEL.findall(normalized))
        handles, routed_handles = _prompt_handles(query, topic, account_ids)
        handle_owners: dict[str, set[str]] = {}
        if routed_handles and resolved_labels:
            for owner_id, label in resolved_labels.items():
                for key in routed_handles & identifiers(label, related=routed_handles):
                    handle_owners.setdefault(_handle_kind(key), set()).add(owner_id)
        return cls(
            handles=handles,
            products=products,
            environments=_environments(topic),
            properties=properties,
            conflict=_conflict(query),
            routed_handles=routed_handles,
            account_ids=account_ids,
            handle_owners=handle_owners,
            short_projects=projects,
            project_owners=project_owners,
            current_transfer=(
                _current_transfer(
                    normalized, resolved_labels, handle_owners.get("code"), next(iter(routed_handles)), get_entity
                )
                if len(routed_handles) == 1 and not handles and not account_ids
                else None
            ),
        )

    def permits(self, text: str, scope_key: str | None = None) -> bool:
        # Textual account references can contradict an object lookup. They
        # are neither proof of the caller's identity nor required on every fact.
        if self.account_ids and set(_ACCOUNT_LABEL.findall(normalize_alias(text))) - self.account_ids:
            return False
        if self.current_transfer:
            if not self.current_transfer.permits(text, scope_key):
                return False
        elif self.handles or self.routed_handles:
            known = self.handles | self.routed_handles
            visible = identifiers(text, related=known) - (self.account_ids - known)
            # Each requested kind is a separate constraint. A release number
            # cannot excuse a wrong ticket. Comparisons can use one fact per ID.
            required = {_handle_kind(key) for key in self.handles}
            # A co-mentioned account or person cannot supply another
            # owner's ID by implication. Their fact must name it explicitly.
            required.update(kind for kind, owners in self.handle_owners.items() if scope_key not in owners)
            if required - {_handle_kind(key) for key in known & visible}:
                return False
            # A resolved owner or topic need not repeat its ID in every fact.
            # Still reject a conflicting value, including mixed-object text.
            requested = required | {_handle_kind(key) for key in self.routed_handles}
            if any(_handle_kind(key) in requested for key in visible - known):
                return False
        if self.products or self.short_projects:
            normalized = normalize_alias(text)
            if self.short_projects:
                visible_projects = _project_labels(normalized)
                if visible_projects - self.short_projects or (
                    not visible_projects and scope_key not in self.project_owners
                ):
                    return False
            if self.products and not any(_mentions_product(normalized, name) for name in self.products):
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
