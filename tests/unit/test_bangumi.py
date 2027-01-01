"""bangumi 模块单元测试。"""

from core.builtins.message.elements import I18NContextElement, PlainElement
from core.loader import ModulesManager
from core.scheduler import CronTrigger
from core.tester import Tester, func_case
from core.tester.mock.http import HTTPMock, MockHTTPResponse
from core.tester.mock.scheduler import get_scheduled_tasks
from core.utils.timezone import core_tz
from modules.bangumi.api import (
    build_day_message,
    build_weekly_message,
    extract_day_items,
    fetch_calendar,
    is_weekly_arg,
    parse_weekday_arg,
)

SAMPLE_CALENDAR = [
    {
        "weekday": {"id": 1, "en": "Mon", "cn": "星期一", "ja": "月曜"},
        "items": [
            {
                "id": 101,
                "url": "https://bgm.tv/subject/101",
                "name": "Original Title One",
                "name_cn": "中文标题一",
                "air_date": "2027-01-04",
            },
            {
                "id": 102,
                "name": "Fallback Japanese Title",
                "name_cn": "   ",
                "air_date": "",
            },
            {
                "id": 103,
                "name": "",
                "name_cn": "",
            },
        ],
    },
    {
        "weekday": {"id": 2, "en": "Tue", "cn": "星期二", "ja": "火曜"},
        "items": [],
    },
]


def _test_is_weekly_arg():
    truthy = ("all", "week", "WEEKLY", "本周", "整周", "一周", "周表", "周报", "  week ")
    falsy = ("", "today", "1", "周一", "invalid")
    return all(is_weekly_arg(x) for x in truthy) and not any(is_weekly_arg(x) for x in falsy)


def _test_parse_weekday_arg():
    cases = [
        ("1", 1),
        ("7", 7),
        ("Mon", 1),
        ("tuesday", 2),
        ("WED", 3),
        ("thurs", 4),
        ("周五", 5),
        ("星期六", 6),
        ("周日", 7),
        ("星期天", 7),
        ("0", None),
        ("8", None),
        ("invalid", None),
        ("   ", None),
    ]
    return all(parse_weekday_arg(raw) == expected for raw, expected in cases)


def _test_extract_day_items():
    items, omitted, total = extract_day_items(SAMPLE_CALENDAR, 1)
    if total != 2 or omitted != 0 or len(items) != 2:
        return False
    first, second = items
    if first.title != "中文标题一" or first.url != "https://bgm.tv/subject/101" or first.air_date != "2027-01-04":
        return False
    if second.title != "Fallback Japanese Title" or second.url != "https://bgm.tv/subject/102":
        return False

    limited, omitted_limited, total_limited = extract_day_items(SAMPLE_CALENDAR, 1, max_items=1)
    return len(limited) == 1 and omitted_limited == 1 and total_limited == 2


def _test_build_day_message():
    chain = build_day_message(SAMPLE_CALENDAR, 1, is_today=True, max_items=1)
    i18n_elems = [el for el in chain.values if isinstance(el, I18NContextElement)]
    keys = [el.key for el in i18n_elems]
    plains = "".join(el.text for el in chain.values if isinstance(el, PlainElement))
    if "bangumi.message.today.1" not in keys or "bangumi.message.truncated" not in keys:
        return False
    item_elem = next((el for el in i18n_elems if el.key == "bangumi.message.item_with_date"), None)
    if (
        item_elem is None
        or item_elem.kwargs.get("title") != "中文标题一"
        or item_elem.kwargs.get("date") != "2027-01-04"
    ):
        return False
    if "https://bgm.tv/subject/101" not in plains:
        return False

    empty_chain = build_day_message(SAMPLE_CALENDAR, 2)
    return (
        len(empty_chain.values) == 1
        and isinstance(empty_chain.values[0], I18NContextElement)
        and empty_chain.values[0].key == "bangumi.message.empty.2"
    )


def _test_build_weekly_message():
    chain = build_weekly_message(SAMPLE_CALENDAR, max_items=1)
    keys = [el.key for el in chain.values if isinstance(el, I18NContextElement)]
    plains = "".join(el.text for el in chain.values if isinstance(el, PlainElement))
    return (
        "bangumi.message.weekly_header" in keys
        and "bangumi.message.weekly_day.1" in keys
        and "bangumi.message.empty.2" in keys
        and "bangumi.message.empty.7" in keys
        and "bangumi.message.truncated" in keys
        and "中文标题一" in plains
    )


async def _test_fetch_calendar_with_mock():
    HTTPMock.clear()
    HTTPMock.enable(strict=True)
    try:
        HTTPMock.register_exact(
            "https://api.bgm.tv/calendar",
            MockHTTPResponse(status_code=200, json_data=SAMPLE_CALENDAR),
            method="GET",
        )
        data = await fetch_calendar("https://api.bgm.tv/calendar")
        if len(data) != 2 or data[0]["weekday"]["id"] != 1:
            return False

        HTTPMock.clear()
        HTTPMock.register_exact(
            "https://api.bgm.tv/calendar",
            MockHTTPResponse(status_code=200, json_data={"unexpected": True}),
            method="GET",
        )
        try:
            await fetch_calendar("https://api.bgm.tv/calendar")
            return False
        except ValueError:
            return True
    finally:
        HTTPMock.clear()
        HTTPMock.disable()


def _test_schedule_triggers_registered():
    mod = ModulesManager.modules.get("bangumi")
    if mod is None or not mod.rss:
        return False
    tasks = get_scheduled_tasks("bangumi")
    if len(tasks) != 2:
        return False
    specs = set()
    for task in tasks:
        trigger = task["trigger"]
        if not isinstance(trigger, CronTrigger) or trigger.timezone != core_tz():
            return False
        fields = {f.name: str(f) for f in trigger.fields}
        specs.add((fields["minute"], fields["hour"], fields["day_of_week"]))
    return specs == {("0", "7", "*"), ("0", "7", "mon")}


def _test_invalid_crontab_fallback():
    from modules.bangumi import DEFAULT_WEEKLY_PUSH_CRONTAB, _build_cron_trigger

    trigger = _build_cron_trigger("invalid cron", DEFAULT_WEEKLY_PUSH_CRONTAB, "weekly_push_crontab")
    fields = {f.name: str(f) for f in trigger.fields}
    return fields["minute"] == "0" and fields["hour"] == "7" and fields["day_of_week"] == "mon"


@func_case
async def test_bangumi_unit(tester: Tester):
    """bangumi 模块纯逻辑与调度配置测试"""
    await tester.test(_test_is_weekly_arg, "整周查询参数识别测试")
    await tester.test(_test_parse_weekday_arg, "星期参数解析测试")
    await tester.test(_test_extract_day_items, "单日条目提取与截断测试")
    await tester.test(_test_build_day_message, "单日消息链拼装测试")
    await tester.test(_test_build_weekly_message, "每周消息链拼装测试")
    await tester.test(_test_fetch_calendar_with_mock, "fetch_calendar 离线 mock 测试")
    await tester.test(_test_schedule_triggers_registered, "每日与每周 CronTrigger 注册测试")
    await tester.test(_test_invalid_crontab_fallback, "非法 Cron 表达式回退测试")
    return tester
