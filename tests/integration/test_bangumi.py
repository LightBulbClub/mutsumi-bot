"""bangumi 模块集成测试。"""

import base64
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock, patch

from PIL import Image as PILImage

from core.alive import Alive
from core.builtins.bot import Bot
from core.builtins.converter import converter
from core.builtins.message.elements import ImageElement
from core.builtins.session.features import Features
from core.database.models import JobQueuePeersTable, JobQueuesTable
from core.queue.contracts import PlatformAPI
from core.tester import Contains, ContainsAll, Exist, Tester, func_case
from core.tester.mock.factory import TestDataFactory
from core.tester.mock.http import HTTPMock, MockHTTPResponse
from core.tester.mock.session import MockMessageSession
from core.tester.mock.scheduler import force_run_schedule


def _tiny_png_b64() -> str:
    buf = BytesIO()
    PILImage.new("RGB", (2, 2), (243, 154, 205)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


SUBSCRIBER_TARGET = "TEST|Group|bangumi_sched"

FULL_WEEK_CALENDAR = [
    {
        "weekday": {"id": weekday_id, "en": en, "cn": cn, "ja": cn},
        "items": [
            {
                "id": 1000 + weekday_id,
                "url": f"https://bgm.tv/subject/{1000 + weekday_id}",
                "name": f"Anime {en}",
                "name_cn": f"测试新番{cn}",
                "air_date": f"2027-01-0{weekday_id}",
            }
        ],
    }
    for weekday_id, en, cn in (
        (1, "Mon", "星期一"),
        (2, "Tue", "星期二"),
        (3, "Wed", "星期三"),
        (4, "Thu", "星期四"),
        (5, "Fri", "星期五"),
        (6, "Sat", "星期六"),
        (7, "Sun", "星期日"),
    )
]


async def _subscribe_bangumi():
    await TestDataFactory.ensure_target(SUBSCRIBER_TARGET, modules=["bangumi"])
    metadata = {
        "target_prefix_list": ["TEST|Group"],
        "sender_prefix_list": ["TEST"],
        "features": converter.unstructure(Features(support_image=True), Features),
    }
    lease_until = datetime.now(UTC) + timedelta(seconds=300)
    await JobQueuePeersTable.update_or_create(
        peer_id="TEST-PEER-BANGUMI",
        defaults={
            "role": "client",
            "service": "TEST",
            "state": "ready",
            "capabilities": ["rpc", "signals"],
            "metadata": metadata,
            "heartbeat_at": datetime.now(UTC),
            "lease_until": lease_until,
        },
    )
    Alive.refresh_peer("TEST-PEER-BANGUMI", "TEST", metadata=metadata, lease_until=lease_until)


@contextmanager
def _support_image_sessions():
    original_async_init = MockMessageSession.async_init

    async def async_init(self, msg):
        await original_async_init(self, msg)
        self.session_info.support_image = True

    with patch.object(MockMessageSession, "async_init", async_init):
        yield


async def _posted_count() -> int:
    return await JobQueuesTable.filter(action=PlatformAPI.post_message.name).count()


async def _test_schedule_skips_when_no_subscribers():
    await JobQueuesTable.all().delete()
    results = await force_run_schedule("bangumi", timeout=25)
    return bool(results) and all(r["success"] for r in results) and await _posted_count() == 0


async def _posted_i18n_keys() -> set[str]:
    keys: set[str] = set()
    rows = await JobQueuesTable.filter(action=PlatformAPI.post_message.name).values("args")
    for row in rows:
        payload = (row.get("args") or {}).get("payload") or {}
        for value in (payload.get("message") or {}).get("values") or []:
            key = value.get("key")
            if isinstance(key, str):
                keys.add(key)
    return keys


async def _test_schedule_pushes_to_subscriber():
    await JobQueuesTable.all().delete()
    await _subscribe_bangumi()
    results = await force_run_schedule("bangumi", timeout=25)
    keys = await _posted_i18n_keys()
    return (
        bool(results)
        and all(r["success"] for r in results)
        and await _posted_count() == 2
        and "bangumi.message.weekly_header" in keys
        and any(k.startswith("bangumi.message.today.") for k in keys)
    )


async def _posted_image_count() -> int:
    count = 0
    rows = await JobQueuesTable.filter(action=PlatformAPI.post_message.name).values("args")
    for row in rows:
        payload = (row.get("args") or {}).get("payload") or {}
        message = payload.get("message") or {}
        values = message.get("values") or []
        if any(isinstance(v, dict) and v.get("_type") in {"Image", "ImageElement"} for v in values):
            count += 1
        elif isinstance(values, dict):
            # PlatformMessageChain 形态下逐平台检查是否存在图片元素。
            for chain in values.values():
                chain_values = (chain or {}).get("values") or []
                if any(isinstance(v, dict) and v.get("_type") in {"Image", "ImageElement"} for v in chain_values):
                    count += 1
                    break
    return count


async def _test_schedule_pushes_images_when_webrender_available():
    await JobQueuesTable.all().delete()
    await _subscribe_bangumi()
    prev = Bot.Info.web_render_status
    Bot.Info.web_render_status = True
    try:
        with patch(
            "modules.bangumi.render.web_render.element_screenshot",
            AsyncMock(return_value=[_tiny_png_b64()]),
        ):
            results = await force_run_schedule("bangumi", timeout=25)
    finally:
        Bot.Info.web_render_status = prev
    return (
        bool(results)
        and all(r["success"] for r in results)
        and await _posted_count() == 2
        and await _posted_image_count() == 2
    )


async def _test_schedule_falls_back_to_text_when_webrender_fails():
    await JobQueuesTable.all().delete()
    await _subscribe_bangumi()
    prev = Bot.Info.web_render_status
    Bot.Info.web_render_status = True
    try:
        with patch(
            "modules.bangumi.render.web_render.element_screenshot",
            AsyncMock(side_effect=RuntimeError("render error")),
        ):
            results = await force_run_schedule("bangumi", timeout=25)
    finally:
        Bot.Info.web_render_status = prev
    keys = await _posted_i18n_keys()
    return (
        bool(results)
        and all(r["success"] for r in results)
        and await _posted_count() == 2
        and await _posted_image_count() == 0
        and "bangumi.message.weekly_header" in keys
        and any(k.startswith("bangumi.message.today.") for k in keys)
    )


@func_case
async def test_bangumi(tester: Tester):
    """bangumi 命令与每日/每周定时推送集成测试"""
    alive = Alive.values.copy()
    prev_wr = Bot.Info.web_render_status
    Bot.Info.web_render_status = False
    HTTPMock.clear()
    HTTPMock.enable(strict=True)
    HTTPMock.register_exact(
        "https://api.bgm.tv/calendar",
        MockHTTPResponse(status_code=200, json_data=FULL_WEEK_CALENDAR),
        method="GET",
    )
    try:
        await tester.integrate("~bangumi", Contains("今日新番放送"), "默认命令应返回今日放送表")
        await tester.integrate(
            "~bangumi 1", ContainsAll("星期一新番放送", "测试新番星期一"), "指定星期数字应返回对应列表"
        )
        await tester.integrate(
            "~bangumi week", ContainsAll("本周新番放送时间表", "测试新番星期日"), "week 子命令应返回整周概览"
        )
        await tester.integrate(
            "~bangumi 本周", ContainsAll("本周新番放送时间表", "测试新番星期一"), "本周别名应返回整周概览"
        )
        await tester.integrate(
            "~bangumi all", ContainsAll("本周新番放送时间表", "测试新番星期日"), "all 应返回整周概览"
        )
        await tester.integrate("~bangumi invalid", Contains("无法识别"), "非法星期参数应返回提示")
        await tester.test(_test_schedule_skips_when_no_subscribers, "无订阅会话时定时任务应跳过推送")
        await tester.test(_test_schedule_pushes_to_subscriber, "WebRender 不可用时定时任务应推送文本")

        Bot.Info.web_render_status = True
        with _support_image_sessions():
            with patch(
                "modules.bangumi.render.web_render.element_screenshot",
                AsyncMock(return_value=[_tiny_png_b64()]),
            ):
                await tester.integrate("~bangumi", Exist(ImageElement), "WebRender 可用时命令应返回图片")
                await tester.integrate("~bangumi all", Exist(ImageElement), "WebRender 可用时周表命令应返回图片")
                await tester.integrate("~bangumi week", Exist(ImageElement), "WebRender 可用时 week 子命令应返回图片")
            with patch(
                "modules.bangumi.render.web_render.element_screenshot",
                AsyncMock(side_effect=RuntimeError("render error")),
            ):
                await tester.integrate("~bangumi", Contains("今日新番放送"), "WebRender 异常时命令应回退文本")
        with patch(
            "modules.bangumi.render.web_render.element_screenshot",
            AsyncMock(return_value=[_tiny_png_b64()]),
        ):
            await tester.integrate(
                "~bangumi",
                Contains("今日新番放送"),
                "平台不支持图片时命令应回退文本",
            )
        await tester.test(_test_schedule_pushes_images_when_webrender_available, "WebRender 可用时定时任务应推送图片")
        await tester.test(_test_schedule_falls_back_to_text_when_webrender_fails, "WebRender 异常时定时任务应回退文本")
    finally:
        Bot.Info.web_render_status = prev_wr
        HTTPMock.clear()
        HTTPMock.disable()
        Alive.values.clear()
        Alive.values.update(alive)
        await JobQueuesTable.all().delete()
        await JobQueuePeersTable.filter(peer_id="TEST-PEER-BANGUMI").delete()

    return tester
