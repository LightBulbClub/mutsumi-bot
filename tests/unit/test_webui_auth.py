"""bots.web.api.auth 单元测试 - 登录失败记录的有界性。"""

import importlib
from datetime import datetime, timedelta, UTC

from core.tester import Tester, func_case

# 包级 __init__ 会导入同名的 auth 端点函数，遮蔽同名子模块，须按模块名取回。
web_auth = importlib.import_module("bots.web.api.auth")


def _restore(original: dict):
    web_auth.login_failed_attempts.clear()
    web_auth.login_failed_attempts.update(original)


def _test_record_login_failure_prunes_expired_window():
    now = datetime.now(UTC)
    original = dict(web_auth.login_failed_attempts)
    try:
        web_auth.login_failed_attempts.clear()
        web_auth.login_failed_attempts["192.0.2.1"] = [now - timedelta(seconds=web_auth.FAILED_ATTEMPT_WINDOW + 60)] * 5
        attempts = web_auth._record_login_failure("192.0.2.1")
        # 窗口外的记录不再计入次数
        return attempts == 1 and len(web_auth.login_failed_attempts["192.0.2.1"]) == 1
    finally:
        _restore(original)


def _test_record_login_failure_bounds_tracked_ips():
    original = dict(web_auth.login_failed_attempts)
    try:
        web_auth.login_failed_attempts.clear()
        now = datetime.now(UTC)
        for index in range(web_auth.MAX_TRACKED_CLIENT_IPS):
            web_auth.login_failed_attempts[f"198.51.100.{index}"] = [now]
        web_auth._record_login_failure("203.0.113.1")
        tracked = len(web_auth.login_failed_attempts)
        return tracked <= web_auth.MAX_TRACKED_CLIENT_IPS and "203.0.113.1" in web_auth.login_failed_attempts
    finally:
        _restore(original)


def _test_shrink_login_failures_drops_stale_entries():
    original = dict(web_auth.login_failed_attempts)
    try:
        now = datetime.now(UTC)
        web_auth.login_failed_attempts.clear()
        web_auth.login_failed_attempts["192.0.2.2"] = [now - timedelta(seconds=web_auth.FAILED_ATTEMPT_WINDOW + 1)]
        web_auth.login_failed_attempts["192.0.2.3"] = [now]
        web_auth._shrink_login_failures(now)
        return list(web_auth.login_failed_attempts) == ["192.0.2.3"]
    finally:
        _restore(original)


@func_case
async def test_webui_auth_failure_tracking(tester: Tester):
    """bots.web.api.auth: 登录失败记录有界性测试"""
    await tester.test(_test_record_login_failure_prunes_expired_window, "失败记录窗口裁剪测试")
    await tester.test(_test_record_login_failure_bounds_tracked_ips, "失败记录来源数量上限测试")
    await tester.test(_test_shrink_login_failures_drops_stale_entries, "失败记录过期清理测试")

    return tester
