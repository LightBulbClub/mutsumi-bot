"""bangumi 模块单元测试。"""

import base64
from io import BytesIO
from unittest.mock import AsyncMock, patch

from PIL import Image as PILImage

from core.builtins.bot import Bot
from core.builtins.message.elements import I18NContextElement, ImageElement, PlainElement
from core.i18n import Locale
from core.loader import ModulesManager
from core.scheduler import CronTrigger
from core.tester import Tester, func_case, mock_config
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
from modules.bangumi.config import BangumiConfig
from modules.bangumi.render import (
    is_webrender_available,
    render_day_html,
    render_day_image,
    render_weekly_html,
    render_weekly_image,
)


def _tiny_png_b64() -> str:
    buf = BytesIO()
    PILImage.new("RGB", (2, 2), (243, 154, 205)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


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
                "images": {
                    "common": "https://lain.bgm.tv/pic/cover/c/00/01.jpg",
                    "medium": "https://lain.bgm.tv/pic/cover/m/00/01.jpg",
                },
            },
            {
                "id": 102,
                "name": "Fallback Japanese Title",
                "name_cn": "   ",
                "air_date": "",
                "images": {
                    "common": "javascript:alert(1)",
                    "large": "https://lain.bgm.tv/pic/cover/l/00/02.jpg",
                },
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
    if (
        first.title != "中文标题一"
        or first.url != "https://bgm.tv/subject/101"
        or first.air_date != "2027-01-04"
        or first.cover_url != "https://lain.bgm.tv/pic/cover/c/00/01.jpg"
    ):
        return False
    if (
        second.title != "Fallback Japanese Title"
        or second.url != "https://bgm.tv/subject/102"
        or second.cover_url != "https://lain.bgm.tv/pic/cover/l/00/02.jpg"
    ):
        return False

    limited, omitted_limited, total_limited = extract_day_items(SAMPLE_CALENDAR, 1, max_items=1)
    return len(limited) == 1 and omitted_limited == 1 and total_limited == 2


def _test_cover_url_validation():
    calendar = [
        {
            "weekday": {"id": 1},
            "items": [
                {
                    "id": 301,
                    "name": "Unsafe Cover",
                    "images": {"common": "https://example.test/a.jpg');background:url(javascript:alert(1)"},
                }
            ],
        }
    ]
    items, _, _ = extract_day_items(calendar, 1)
    if len(items) != 1 or items[0].cover_url != "":
        return False

    http_calendar = [
        {
            "weekday": {"id": 1},
            "items": [
                {
                    "id": 302,
                    "name": "HTTP Cover",
                    "images": {"common": "http://lain.bgm.tv/pic/cover/c/x.jpg"},
                }
            ],
        }
    ]
    http_items, _, _ = extract_day_items(http_calendar, 1)
    return len(http_items) == 1 and http_items[0].cover_url == "https://lain.bgm.tv/pic/cover/c/x.jpg"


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


def _test_webrender_availability_flags():
    prev = Bot.Info.web_render_status
    try:
        Bot.Info.web_render_status = False
        if is_webrender_available():
            return False
        Bot.Info.web_render_status = True
        if not is_webrender_available():
            return False
        with mock_config(BangumiConfig, render_image=False):
            return not is_webrender_available()
    finally:
        Bot.Info.web_render_status = prev


async def _test_render_html_templates():
    locale = Locale("zh_cn")
    xss_calendar = [
        {
            "weekday": {"id": 1},
            "items": [
                {
                    "id": 201,
                    "name": "Raw <script>alert(1)</script>",
                    "name_cn": "测试番剧 <b>1</b>",
                    "air_date": "2027-01-04",
                    "images": {"common": "https://lain.bgm.tv/pic/cover/c/x.jpg"},
                }
            ],
        }
    ]
    day_html = await render_day_html(xss_calendar, 1, locale=locale, is_today=True, dark_mode=True)
    if (
        "今日新番放送（星期一，共 1 部）" not in day_html
        or "https://lain.bgm.tv/pic/cover/c/x.jpg" not in day_html
        or "<script>alert(1)</script>" in day_html
        or "&lt;script&gt;alert(1)&lt;/script&gt;" not in day_html
        or "--text-color: #e9e4ea;" not in day_html
    ):
        return False

    empty_html = await render_day_html(SAMPLE_CALENDAR, 2, locale=locale)
    if "星期二暂无新番放送。" not in empty_html:
        return False

    weekly_html = await render_weekly_html(SAMPLE_CALENDAR, locale=locale, max_items=1)
    return (
        "本周新番放送时间表" in weekly_html
        and "星期一（2 部）" in weekly_html
        and "……其余 1 部已省略。" in weekly_html
        and "星期二暂无新番放送。" in weekly_html
    )


async def _test_render_image_gating_and_fallback():
    locale = Locale("zh_cn")
    prev = Bot.Info.web_render_status
    tiny_b64 = _tiny_png_b64()
    cover_response = {"status": 200, "content_type": "image/png", "data": tiny_b64}
    try:
        # WebRender 不可用时不调用截图接口。
        Bot.Info.web_render_status = False
        mock_shot = AsyncMock(return_value=[tiny_b64])
        with patch("modules.bangumi.render.web_render.get_raw", AsyncMock(return_value=cover_response)):
            with patch("modules.bangumi.render.web_render.element_screenshot", mock_shot):
                if await render_day_image(SAMPLE_CALENDAR, 1, locale=locale) is not None:
                    return False
                if await render_weekly_image(SAMPLE_CALENDAR, locale=locale) is not None:
                    return False
                if mock_shot.await_count != 0:
                    return False

            # WebRender 可用时返回 ImageElement 列表。
            Bot.Info.web_render_status = True
            with patch("modules.bangumi.render.web_render.element_screenshot", mock_shot):
                day_imgs = await render_day_image(SAMPLE_CALENDAR, 1, locale=locale)
                weekly_imgs = await render_weekly_image(SAMPLE_CALENDAR, locale=locale)
                if not day_imgs or not isinstance(day_imgs[0], ImageElement):
                    return False
                if not weekly_imgs or not isinstance(weekly_imgs[0], ImageElement):
                    return False
                if mock_shot.await_count != 2:
                    return False

            # 截图异常或返回空结果时返回 None，由调用方回退文本。
            with patch(
                "modules.bangumi.render.web_render.element_screenshot",
                AsyncMock(side_effect=RuntimeError("boom")),
            ):
                if await render_day_image(SAMPLE_CALENDAR, 1, locale=locale) is not None:
                    return False
            with patch("modules.bangumi.render.web_render.element_screenshot", AsyncMock(return_value=[])):
                return await render_weekly_image(SAMPLE_CALENDAR, locale=locale) is None
    finally:
        Bot.Info.web_render_status = prev


async def _test_inline_cover_data():
    locale = Locale("zh_cn")
    tiny_b64 = _tiny_png_b64()
    cover_response = {"status": 200, "content_type": "image/png", "data": tiny_b64}
    with patch("modules.bangumi.render.web_render.get_raw", AsyncMock(return_value=cover_response)):
        html = await render_day_html(SAMPLE_CALENDAR, 1, locale=locale, inline_covers=True)
    if "data:image/png;base64," not in html or "https://lain.bgm.tv/pic/cover/c/00/01.jpg" in html:
        return False

    with patch(
        "modules.bangumi.render.web_render.get_raw",
        AsyncMock(side_effect=RuntimeError("cover failed")),
    ):
        fallback_html = await render_weekly_html(SAMPLE_CALENDAR, locale=locale, inline_covers=True)
    return "https://lain.bgm.tv/pic/cover/c/00/01.jpg" not in fallback_html and "<span>1</span>" in fallback_html


@func_case
async def test_bangumi_unit(tester: Tester):
    """bangumi 模块纯逻辑与调度配置测试"""
    await tester.test(_test_is_weekly_arg, "整周查询参数识别测试")
    await tester.test(_test_parse_weekday_arg, "星期参数解析测试")
    await tester.test(_test_extract_day_items, "单日条目提取与截断测试")
    await tester.test(_test_cover_url_validation, "封面 URL 注入防护测试")
    await tester.test(_test_build_day_message, "单日消息链拼装测试")
    await tester.test(_test_build_weekly_message, "每周消息链拼装测试")
    await tester.test(_test_fetch_calendar_with_mock, "fetch_calendar 离线 mock 测试")
    await tester.test(_test_schedule_triggers_registered, "每日与每周 CronTrigger 注册测试")
    await tester.test(_test_invalid_crontab_fallback, "非法 Cron 表达式回退测试")
    await tester.test(_test_webrender_availability_flags, "WebRender 可用性开关判断测试")
    await tester.test(_test_render_html_templates, "单日与每周 HTML 模板渲染与转义测试")
    await tester.test(_test_render_image_gating_and_fallback, "WebRender 门禁与异常回退测试")
    await tester.test(_test_inline_cover_data, "图片渲染内嵌封面与失败占位测试")
    return tester
