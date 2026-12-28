"""Explicit value changes should reach review without penalizing ordinary restatements."""

import pytest

from octop_memory.domain.evidence_values import value_risk


@pytest.mark.parametrize(
    ("source", "assertion"),
    [
        ("项目预算为3万元。", "项目预算为50000元。"),
        ("Budget USD 1,500.00", "Budget $150.00"),
        ("The rent is $800", "Rent is 800 euros"),
        ("上限人民币五千元", "预算上限为500元"),
        ("I paid 65.09 dollars", "Cost USD 65.90"),
        ("Atlas balance is -$25.", "Atlas balance is $25."),
        ("Atlas balance is $-25.", "Atlas balance is $25."),
        ("余额 \N{MINUS SIGN}￥1,200", "余额 1200 元"),
        ("余额\N{FULLWIDTH HYPHEN-MINUS}1200元", "余额 1200 元"),
        ("预算是 5 千元", "上限 5 万元"),
    ],
)
def test_amount_change(source: str, assertion: str) -> None:
    assert value_risk(source, assertion) == "amount_changed"


@pytest.mark.parametrize(
    ("source", "assertion"),
    [
        ("每周 9 点发", "每周 8 点发送"),
        ("发版还需两天", "预计要 3 days"),
        ("2024 年毕业", "用户将于 2025 年毕业"),
        ("9 月 12 日", "9月 13 号"),
        ("计划花 1h 30min", "预计用 100 分钟"),
        ("3:05 PM", "15:50"),
        ("Version 2 ships at 4 PM", "Version 2 ships at 4 am"),
        ("明天下午三点半", "明天16:30"),
        ("计划在 2026-02-08 发布", "计划在2027年2月8日发布"),
        ("2026年10月3日", "2026/10/04"),
        ("I signed on June 3, 2024", "I signed on Jun 4, 2024"),
        ("9月1号", "9月2日"),
        ("时间偏差 \N{MINUS SIGN}5 分钟", "时间偏差 5 分钟"),
        ("预计用2个小时", "预计用90分钟"),
    ],
)
def test_time_change(source: str, assertion: str) -> None:
    assert value_risk(source, assertion) == "time_changed"


@pytest.mark.parametrize(
    ("source", "assertion"),
    [
        ("5 kg", "500 g"),
        ("浇水 300 毫升", "浇水 300 升"),
        ("15 millilitres", "15 litres"),
        ("12%", "20 percent"),
        ("10公里", "11 km"),
        ("本月收益率为-20%。", "本月收益率为20%。"),
        ("体重变化 \N{MINUS SIGN}2 kg", "体重变化 2000g"),
        ("变化量 3 km", "变化量 \N{FULLWIDTH HYPHEN-MINUS}3000 米"),
        ("收益率为10-20%", "收益率为-20%"),
    ],
)
def test_quantity_change(source: str, assertion: str) -> None:
    assert value_risk(source, assertion) == "quantity_changed"


@pytest.mark.parametrize(
    ("source", "assertion"),
    [
        ("住宿费用为900元，餐费为200元", "住宿费用是950元"),
        ("明天我去上海", "用户今天去上海"),
        ("See you the day after tomorrow", "Meeting tomorrow"),
        ("上周四签字", "上周五签字"),
        ("Meeting next Tuesday", "Meeting this Tuesday"),
        ("I will move this month", "The move is next month"),
        ("下个月交付", "本月交付"),
        ("收益率为10-20%", "收益率为20%"),
        ("收益率为 10% - 20%", "收益率为 20%"),
        ("The price is $10-$20", "Price -$20"),
        ("The price is $10-$20.", "The price is $20."),
        ("10 元 - 20 元", "20 元"),
        ("10 km - 20 km", "20 km"),
        ("-$25", "$-25"),
        ("\N{MINUS SIGN} USD 1,000", "-1000 dollars"),
        ("\N{FULLWIDTH HYPHEN-MINUS}12\N{FULLWIDTH PERCENT SIGN}", "\N{MINUS SIGN}12 percent"),
        ("-3 kg", "-3000 g"),
        ("-1小时30分钟", "-90 min"),
        ("费用 3,000.00 美元", "USD 3000"),
        ("月租为人民币1.5万", "月租为15,000元"),
        ("Approved $12k", "Budget 12,000 dollars"),
        ("我们有2.5万人民币", "CNY 25000"),
        ("住宿900元，餐饮200元", "餐饮费为200元"),
        ("3:05 p.m.", "15:05"),
        ("每周一次周二开会", "用户周二开会"),
        ("每周一次", "每周周二"),
        ("1h 30min", "90 分钟"),
        ("1小时30分钟", "1.5 小时"),
        ("下午三点三十分", "15:30"),
        ("昨天十点", "昨天上午10点"),
        ("明天下午三点半", "tomorrow at 15:30"),
        ("下周四", "Next Thursday"),
        ("2024年2月3日", "2024-02-03"),
        ("今年12月15日", "2025年12月15日"),
        ("last year", "2024年"),
        ("2 hours", "120分钟"),
        ("5 公里", "5000 米"),
        ("1.5 L", "1500毫升"),
        ("1,500 mL", "1.5 liters"),
        ("5 公斤", "5,000 g"),
        ("1.5千克", "1500克"),
        ("10ms", "30 m"),
        ("PR #345 v1.2.3", "issue 346 v1.2.4"),
        ("Tomorrow I'll buy a book.", "I'm planning to buy a book."),
        ("We may spend $100 on this.", "There is a budget."),
        ("The deadline is Friday", "The budget is $150"),
        ("3元", "订单号800"),
        ("明天上午去买书", "用户明天买书"),
    ],
)
def test_equivalent_or_not_directly_comparable(source: str, assertion: str) -> None:
    assert value_risk(source, assertion) is None
