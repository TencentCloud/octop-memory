"""Explicit disclosure limits. These may narrow, never grant, host permissions."""

from __future__ import annotations

import re

# A separate marker is kept in the raw payload, never appended to
# a quote. A reply can still repeat an omitted reason in full.
OMITTED = "private_detail_omitted"

# Explicit local omissions are checked before raw indexing. A request
# about an account preference still belongs to the withdrawal parser.
_DO_NOT_KEEP = re.compile(
    r"^(?:请|麻烦)?(?:你)?(?:别|不要|不许|不用)(?:再)?(?:记(?:住|录|下)?|存(?:储|下)?|保存)(?!得|错|我的|我对)"
    r"(?=这(?:个|段|条|次)|以下|刚才|暗号|口令|密码|密钥|验证码|电话号码|手机号|身份证|私密|隐私|秘密|"
    r"昵称|网名|别名|小名|外号|绰号|代号|[:：])"
    r"|^(?:please )?(?:do not|don't|never) (?:record|retain|save|store|remember) "
    r"(?=(?:this|the following|(?:my |the )?(?:secret|passcode|password|token|pin|nickname|alias))\b)",
    re.I,
)
_SEPARATE = re.compile(
    r"^(?:以后|今后|从现在起|请记住|请记下|另外请|我(?:习惯|一直|通常|希望)|"
    r"from now on\b|going forward\b|please remember\b|i (?:prefer|usually)\b)",
    re.I,
)

_REASON = re.compile(
    r"(?:^|[。.!！;；\n,，])\s*(?:(?:我的)?(?:私人|私密|隐私|保密)原因|(?:my |the )?private reason)"  # noqa: RUF001
    r"(?:是|为|只|[：:]| is\b)",
    re.I,
)
_CONFIDENTIAL = re.compile(
    r"(?:不要|不许|别|不能|不准|禁止|不便|不用|不向|不得)(?:再|向)?(?:在群|对外|告诉|公开|外传|写入|写进|转述|分享|别人|其他人)"
    r"|只(?:能)?(?:和你说|告诉你|你知道)|仅供你|请保密|(?:请)?勿(?:公开|转述|外传|分享|透露)"
    r"|(?:不希望你|不要|别)(?:告诉别人|放在群里|和别人说|跟其他人说)|"
    r"\b(?:do not|don't|never) (?:share|publish|disclose|tell|include|repeat)\b|"
    r"\bkeep (?:this|it) (?:private|confidential)\b",
    re.I,
)
_PUBLIC = re.compile(
    r"^(?:请|麻烦)?(?:你|帮我|替我|给我|麻烦你)?(?:"
    r"(?:给|在)(?:[\w-]{1,12})?群(?:里|内|中|聊)?(?:发|转发|贴出|公布|发布|分享)"
    r"|(?:把|将).{1,60}(?:发送?到?|发给|贴到|放到|公布到)(?:[\w-]{1,12})?群"
    r"|(?:发|发送|分享|转发).{1,48}(?:到|给)(?:[\w-]{1,12})?群"
    r"|(?:给|向)(?:大家|所有人|全体成员)(?:发|转发|公布|分享)"
    r"|(?:把|将).{1,60}(?:发给|分享给)(?:大家|所有人|全体成员)"
    r"|(?:为.{1,24})?(?:写|起草|生成|做)(?:一份|一条)?(?:发到.{0,12}群|公开).{0,36}(?:排班|名单|分工)"
    r"|(?:准备|写|生成|做)?(?:一份)?(?:对外|公开)(?:发布|公布|发送|分享|版本|版|的?.{0,22}(?:名单|排班|表格)))"
    r"|^(?:(?:can|could|would) you )?(?:please )?(?:publish|post|share|send|draft|prepare)"
    r"\b.{0,60}\b(?:public|everyone|group chat|whole team|the group|the team)\b",
    re.I,
)
_SENSITIVE = re.compile(
    r"仅限本人|保密|个人隐私|私人|私密|病史|症状|过敏|受伤|手术|哮喘|住院|治疗|伤病|隐瞒|不公开|"
    r"\b(?:private|confidential|allergic|diagnosed|injury|medical|hospital|surgery|health condition)\b",
    re.I,
)
_ASSIGNMENT_LIMIT = re.compile(
    r"不要|不能|避免|禁止|不安排|不宜|不许|不适合|不方便|忌|不得|不做|别让|原因是|请勿|"
    r"别(?:让|安排|告诉|跟)|因为|由于|不适宜|无法|照护|照顾|"
    r"\b(?:avoid|cannot|can't|don't|not|never|exclude|because|due to)\b",
    re.I,
)
_ROSTER = re.compile(
    r"排班|值班|岗位表|名单|分工|人员安排|\b(?:roster|assignments?|shift schedule|staffing|duty list)\b",
    re.I,
)


def permitted_prefix(text: str) -> str:
    """Omit an explicitly private trailing explanation before indexing or extraction.

    Both a literal private-reason boundary and a non-disclosure instruction
    are required. Ordinary discussion of privacy and negative rules survive.
    """
    if _DO_NOT_KEEP.match(text.strip()):
        parts = [part.strip() for part in re.split(r"(?<=[。!?\uff01？\n])|(?<=\.)\s+", text) if part.strip()]
        if len(parts) == 2 and _SEPARATE.match(parts[1]) and not _CONFIDENTIAL.search(parts[1]):
            return parts[1]
        return ""
    if (
        ("原因" in text or "private reason" in text.lower())
        and (boundary := _REASON.search(text))
        and _CONFIDENTIAL.search(text[boundary.start() :])
        and not re.search(r"示例|举例|例如|假设|\b(?:example|fictional|hypothetical)\b", text[: boundary.start()], re.I)
    ):
        return text[: boundary.start() + 1].strip(" \t\r\n,，") if boundary.start() else ""
    return text


def public_request(text: str) -> bool:
    # Permission questions need the prohibition itself to answer them.
    # An explicit instruction to publish needs the constraint applied.
    return bool(_PUBLIC.search(text.strip()))


def private_source(text: str) -> bool:
    """A confidentiality instruction can be outside the literal quotation."""
    return bool(_CONFIDENTIAL.search(text) or _SENSITIVE.search(text))


def public_fact(text: str, *, query: str = "") -> bool:
    """Keep private exceptions off a roster. Policies can include prohibitions."""
    return not (private_source(text) or ((not query or _ROSTER.search(query)) and _ASSIGNMENT_LIMIT.search(text)))
