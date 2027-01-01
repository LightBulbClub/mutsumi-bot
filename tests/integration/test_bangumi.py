"""bangumi 模块集成测试。"""

from datetime import UTC, datetime, timedelta

from core.alive import Alive
from core.database.models import JobQueuePeersTable, JobQueuesTable
from core.queue.contracts import PlatformAPI
from core.tester import Contains, ContainsAll, Tester, func_case
from core.tester.mock.factory import TestDataFactory
from core.tester.mock.http import HTTPMock, MockHTTPResponse
from core.tester.mock.scheduler import force_run_schedule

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


@func_case
async def test_bangumi(tester: Tester):
    """bangumi 命令与每日/每周定时推送集成测试"""
    alive = Alive.values.copy()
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
        await tester.test(_test_schedule_pushes_to_subscriber, "定时任务应向已启用会话推送")
    finally:
        HTTPMock.clear()
        HTTPMock.disable()
        Alive.values.clear()
        Alive.values.update(alive)
        await JobQueuesTable.all().delete()
        await JobQueuePeersTable.filter(peer_id="TEST-PEER-BANGUMI").delete()

    return tester
