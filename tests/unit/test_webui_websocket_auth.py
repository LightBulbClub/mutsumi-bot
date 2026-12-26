"""bots.web.api.auth 单元测试 - WebSocket 握手鉴权。"""

import importlib
import inspect
from datetime import datetime, timedelta, UTC
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from fastapi.responses import Response

from core.tester import Tester, func_case

# 包级 __init__ 会导入同名的 auth 端点函数，遮蔽同名子模块，须按模块名取回。
web_auth = importlib.import_module("bots.web.api.auth")

HOST = "127.0.0.1:6485"
ORIGIN = f"http://{HOST}"


class _StubWebSocket:
    def __init__(
        self, headers: dict | None = None, cookies: dict | None = None, query: dict | None = None, host="127.0.0.1"
    ):
        self.headers = headers or {}
        self.cookies = cookies or {}
        self.query_params = query or {}
        self.client = SimpleNamespace(host=host) if host else None


def _token(ttl: timedelta = timedelta(hours=1)) -> str:
    now = datetime.now(UTC)
    return jwt.encode({"exp": now + ttl, "iat": now, "iss": "auth-api"}, web_auth.jwt_secret, algorithm="HS256")


def _missing_password():
    with TemporaryDirectory() as temp_dir:
        return patch.object(web_auth, "PASSWORD_PATH", Path(temp_dir) / ".password")


def _test_websocket_rejects_cross_origin():
    with _missing_password():
        websocket = _StubWebSocket(
            headers={"origin": "https://evil.example", "host": HOST},
            cookies={web_auth.AUTH_COOKIE_NAME: _token()},
        )
        return web_auth.websocket_authorized(websocket) is False


def _test_websocket_allows_loopback_without_token():
    with _missing_password():
        return web_auth.websocket_authorized(_StubWebSocket(headers={"origin": ORIGIN, "host": HOST})) is True


def _test_websocket_allows_valid_cookie_token():
    with TemporaryDirectory() as temp_dir:
        password_path = Path(temp_dir) / ".password"
        password_path.write_text('{"last_updated": 0}', encoding="utf-8")
        with patch.object(web_auth, "PASSWORD_PATH", password_path):
            websocket = _StubWebSocket(
                headers={"origin": ORIGIN, "host": HOST},
                cookies={web_auth.AUTH_COOKIE_NAME: _token()},
                host="192.0.2.10",
            )
            return web_auth.websocket_authorized(websocket) is True


def _test_websocket_allows_query_token():
    with _missing_password():
        websocket = _StubWebSocket(headers={"host": HOST}, query={"token": _token()}, host="192.0.2.10")
        return web_auth.websocket_authorized(websocket) is True


def _test_websocket_rejects_invalid_token():
    with _missing_password():
        websocket = _StubWebSocket(
            headers={"origin": ORIGIN, "host": HOST},
            cookies={web_auth.AUTH_COOKIE_NAME: "not-a-token"},
            host="192.0.2.10",
        )
        return web_auth.websocket_authorized(websocket) is False


def _test_websocket_requires_token_for_remote_client():
    with TemporaryDirectory() as temp_dir:
        password_path = Path(temp_dir) / ".password"
        password_path.write_text('{"last_updated": 0}', encoding="utf-8")
        with patch.object(web_auth, "PASSWORD_PATH", password_path):
            websocket = _StubWebSocket(headers={"origin": ORIGIN, "host": HOST}, host="192.0.2.10")
            return web_auth.websocket_authorized(websocket) is False


def _test_websocket_requires_token_for_loopback_when_password_set():
    with TemporaryDirectory() as temp_dir:
        password_path = Path(temp_dir) / ".password"
        password_path.write_text('{"last_updated": 0}', encoding="utf-8")
        with patch.object(web_auth, "PASSWORD_PATH", password_path):
            websocket = _StubWebSocket(headers={"origin": ORIGIN, "host": HOST}, host="127.0.0.1")
            return web_auth.websocket_authorized(websocket) is False


def _test_websocket_rejects_expired_token():
    with _missing_password():
        websocket = _StubWebSocket(
            headers={"origin": ORIGIN, "host": HOST},
            cookies={web_auth.AUTH_COOKIE_NAME: _token(timedelta(hours=-1))},
            host="192.0.2.10",
        )
        return web_auth.websocket_authorized(websocket) is False


async def _test_verify_refreshes_auth_cookie():
    token = _token()
    request = SimpleNamespace(headers={"authorization": f"Bearer {token}"})
    response = Response()
    with _missing_password():
        await inspect.unwrap(web_auth.verify_token)(request, response)
    return token in response.headers.get("set-cookie", "")


@func_case
async def test_websocket_authorization(tester: Tester):
    """bots.web.api.auth: WebSocket 握手鉴权测试"""
    await tester.test(_test_websocket_rejects_cross_origin, "拒绝跨源握手")
    await tester.test(_test_websocket_allows_loopback_without_token, "放行本机无令牌握手")
    await tester.test(_test_websocket_allows_valid_cookie_token, "放行有效 Cookie 令牌")
    await tester.test(_test_websocket_allows_query_token, "放行查询参数令牌")
    await tester.test(_test_websocket_rejects_invalid_token, "拒绝无效令牌")
    await tester.test(_test_websocket_rejects_expired_token, "拒绝过期令牌")
    await tester.test(_test_websocket_requires_token_for_remote_client, "远程来源须携带令牌")
    await tester.test(
        _test_websocket_requires_token_for_loopback_when_password_set,
        "设置密码后回环来源也须携带令牌",
    )
    await tester.test(_test_verify_refreshes_auth_cookie, "校验接口刷新 WebSocket 凭据")

    return tester
