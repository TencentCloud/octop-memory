"""Compare explicit values in one quoted passage and one proposed assertion.

Only compare like fields that occur on both sides. A fact can omit unrelated
values from a longer quote. No inference from bare numbers, conversion between
currencies, clock access or model calls.
"""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal

from octop_memory.domain.alias import normalize_alias

# Require a currency or an explicit unit. Bound digit runs before parsing
# Decimal so a pasted identifier cannot become an arbitrary precision input.
_NUMBER = r"(?:\d{1,3}(?:,\d{3}){1,4}|\d{1,15})(?:\.\d{1,8})?"
_CURRENCY = r"人民币|美元|美金|欧元|英镑|元|[$¥€£]|(?:cny|rmb|usd|eur|gbp|dollars?|yuan|euros?)(?![a-z])"
_SCALE = r"(?:千|万|亿|(?:k|thousand|million|billion)(?![a-z]))"
_MONEY = re.compile(
    rf"(?<![a-z])({_CURRENCY})\s*(-?{_NUMBER})\s*({_SCALE})?(?![\d]|\.\d)"
    rf"|(?<![a-z\d.])(-?{_NUMBER})\s*({_SCALE})?\s*({_CURRENCY})"
)
_SCALES = {"k": 1000, "千": 1000, "thousand": 1000, "万": 10000, "million": 10**6, "亿": 10**8, "billion": 10**9}
_CURRENCIES = {
    **dict.fromkeys(["人民币", "元", "¥", "cny", "rmb", "yuan"], "cny"),
    **dict.fromkeys(["美元", "美金", "$", "usd", "dollar", "dollars"], "usd"),
    **dict.fromkeys(["欧元", "€", "eur", "euro", "euros"], "eur"),
    **dict.fromkeys(["英镑", "£", "gbp"], "gbp"),
}
_UNITS = {
    **dict.fromkeys(("天", "day"), ("duration", 86400)),
    **dict.fromkeys(("小时", "hour", "hr", "h"), ("duration", 3600)),
    **dict.fromkeys(("分钟", "minute", "min"), ("duration", 60)),
    **dict.fromkeys(("秒", "second", "sec"), ("duration", 1)),
    **dict.fromkeys(("千克", "公斤", "kg"), ("mass", 1000)),
    **dict.fromkeys(("克", "g"), ("mass", 1)),
    **dict.fromkeys(("公里", "千米", "km"), ("distance", 1000)),
    **dict.fromkeys(("米", "m"), ("distance", 1)),
    **dict.fromkeys(("升", "l", "liter", "litre"), ("volume", 1000)),
    **dict.fromkeys(("毫升", "ml", "milliliter", "millilitre"), ("volume", 1)),
    **dict.fromkeys(("%", "percent"), ("percentage", 1)),
}
_RANGE = re.compile(rf"(\d\s*(?:{_CURRENCY}|(?:{'|'.join(_UNITS)})s?)?)\s*-\s*(?=(?:{_CURRENCY})?\s*-?\d)")
_MINUS = re.compile(rf"-\s*({_CURRENCY})?\s*(?=\d)")
_QUANTITY = re.compile(rf"(?<![a-z\d.])(-?{_NUMBER})\s*(?!ms)({'|'.join(_UNITS)})s?(?![a-z])")

_DATE = re.compile(
    r"(?<!\d)(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"
    r"|(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)"
)
_MONTHS = "january february march april may june july august september october november december"
_MONTH = {key: i for i, name in enumerate(_MONTHS.split(), 1) for key in (name, name[:3])}
_EN_DATE = re.compile(rf"\b({'|'.join(_MONTH)})\.? (\d{{1,2}})(?:st|nd|rd|th)?(?:,? (\d{{4}}))?\b")
_CLOCK = re.compile(
    r"(?<!\d)(上午|凌晨|中午|下午|晚上)?\s*(\d{1,2})"
    r"(?::([0-5]\d)|\s*[点时]\s*(半|\d{1,2})?分?)?\s*([ap]\.?m\.?(?![a-z]))?(?!\d)"
)
_RELATIVE = {
    "day": ("前天 昨天 今天 明天 后天", "day before yesterday|yesterday|today|tomorrow|day after tomorrow"),
    "week": ("上周 本周 下周", "last week|this week|next week"),
    "month": ("上个月 本月 下个月", "last month|this month|next month"),
    "relative_year": ("去年 今年 明年", "last year|this year|next year"),
    "weekday": ("周一 周二 周三 周四 周五 周六 周日", "monday|tuesday|wednesday|thursday|friday|saturday|sunday"),
}


# Only simple Chinese numerals followed by a value marker, never identifiers.
_CN_NUMBER = re.compile(
    r"(?<![一二三四五六七八九十两百千万])(?:[一二三四五六七八九两]?十[一二三四五六七八九]?|[一二三四五六七八九两])"
    r"(?=点|时|分|天|[千万元]|个?小时)"
)


def _cn_number(match: re.Match[str]) -> str:
    digits = "零一二三四五六七八九"
    a, ten, b = match[0].replace("两", "二").partition("十")
    return str(digits.index(a or "一") * 10 + digits.index(b or "零") if ten else digits.index(a))


def _values(text: str) -> dict[str, set[object]]:
    values: dict[str, set[object]] = defaultdict(set)
    text = _CN_NUMBER.sub(_cn_number, text).replace("个小时", "小时")
    # Separate ranges before moving a unary minus inside a currency prefix.
    # Preserve the original hyphens for dates.
    numeric = _RANGE.sub(r"\1 to ", text.replace("\N{MINUS SIGN}", "-"))
    numeric = _MINUS.sub(r"\1-", numeric)
    for prefix, number, factor, amount, scale, suffix in _MONEY.findall(numeric):
        n = Decimal((number or amount).replace(",", "")) * _SCALES.get(factor or scale, 1)
        values["money"].add((_CURRENCIES[prefix or suffix], n))
    # Adjacent durations such as "1 hour 30 min" describe a single value.
    duration_end, duration, last_unit = -1, Decimal(0), 0
    for match in _QUANTITY.finditer(numeric):
        number, unit = match.groups()
        kind, multiplier = _UNITS[unit]
        amount_value = Decimal(number.replace(",", "")) * multiplier
        if kind == "duration":
            if duration_end >= 0 and multiplier < last_unit and not numeric[duration_end : match.start()].strip():
                amount_value = duration + amount_value.copy_sign(duration)
            elif duration_end >= 0:
                values[kind].add(duration)
            duration_end, duration, last_unit = match.end(), amount_value, multiplier
        else:
            values[kind].add(amount_value)
    if duration_end >= 0:
        values["duration"].add(duration)

    for year in re.findall(r"(?<!\d)\d{4}(?=\s*年)", text):
        values["year"].add(int(year))
    for year, month, day, y, m, d in _DATE.findall(text):
        values["date"].add((int(month or m), int(day or d)))
        if year or y:
            values["year"].add(int(year or y))
    for month, day, year in _EN_DATE.findall(text):
        values["date"].add((_MONTH[month], int(day)))
        if year:
            values["year"].add(int(year))
    for match in _CLOCK.finditer(text):
        period, hour, minute, chinese, ampm = match.groups()
        if not (period or minute or chinese is not None or ampm or "点" in match[0] or "时" in match[0]):
            continue
        h = int(hour)
        if h > 23:
            continue
        if (period in ("中午", "下午", "晚上") or (ampm or "").startswith("p")) and h < 12:
            h += 12
        elif h == 12 and (period == "凌晨" or (ampm or "").startswith("a")):
            h = 0
        values["clock"].add((h, 30 if chinese == "半" else int(minute or chinese or 0)))

    text = re.sub(r"周([一二三四五六])(?=次|回|场|趟|遍)", r"周 \1", text)
    text = text.replace("星期", "周").replace("周天", "周日").replace("这周", "本周")
    text = text.replace("day after tomorrow", "后天").replace("day before yesterday", "前天")
    text = re.sub(rf"\b(next|last|this) (?=(?:{_RELATIVE['weekday'][1]})\b)", r"\1 week ", text)
    for kind, (zh, en) in _RELATIVE.items():
        for key, name in zip(zh.split(), en.split("|"), strict=True):
            if key in text or re.search(rf"\b{name}\b", text):
                values[kind].add(key)
    return values


def value_risk(quote: str, assertion: str) -> str | None:
    """Return a stable review reason for a changed, comparable value."""
    source = normalize_alias(quote)
    target = normalize_alias(assertion)
    if source == target:
        return None
    before, after = _values(source), _values(target)
    for kind, asserted in after.items():
        if kind in before and not asserted.issubset(before[kind]):
            if kind == "money":
                return "amount_changed"
            if kind in ("mass", "distance", "percentage", "volume"):
                return "quantity_changed"
            return "time_changed"
    return None
