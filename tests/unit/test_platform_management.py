"""平台成员管理操作的目标身份单元测试。"""

from unittest.mock import AsyncMock, patch

import bots.onebot.context as onebot_context
from core.builtins.message.chain import MessageChain
from core.builtins.session.info import SessionInfo
from core.tester import Tester, func_case


async def _test_onebot_native_permission_queries_requested_member():
    session = SessionInfo(
        target_id="QQ|Group|123",
        target_from="QQ|Group",
        sender_id="QQ|111",
        sender_from="QQ",
        client_name="QQ",
        session_id="onebot-native-permission",
    )
    call_action = AsyncMock(return_value={"role": "admin"})
    with patch.object(onebot_context.aiocqhttp_bot, "call_action", new=call_action):
        target_is_admin = await onebot_context.OneBotContextManager.check_native_permission(session, "QQ|222")
        call_action.reset_mock()
        call_action.return_value = {"role": "member"}
        target_is_member = await onebot_context.OneBotContextManager.check_native_permission(session, "QQ|222")
    return (
        target_is_admin is True
        and target_is_member is False
        and {"group_id": 123, "user_id": 222}.items() <= call_action.await_args.kwargs.items()
    )


async def _test_onebot_private_list_failure_returns_empty():
    session = SessionInfo(
        target_id="QQ|Group|123",
        target_from="QQ|Group",
        sender_id="QQ|123",
        sender_from="QQ",
        client_name="QQ",
        session_id="onebot-private-list-failure",
    )
    send = AsyncMock()
    with (
        patch.object(
            onebot_context,
            "get_available_private_list",
            new=AsyncMock(side_effect=RuntimeError("friend list failed")),
        ),
        patch.object(onebot_context.OneBotContextManager, "send_message", new=send),
    ):
        try:
            result = await onebot_context.OneBotContextManager.send_private_msg(
                session,
                "QQ|456",
                MessageChain.assign("hello"),
            )
        except Exception:
            return False
    return result == [] and send.await_count == 0


@func_case
async def test_platform_management(tester: Tester):
    """平台管理操作必须作用于显式指定的成员。"""
    await tester.test(
        _test_onebot_native_permission_queries_requested_member,
        "OneBot 原生权限查询指定成员",
    )
    await tester.test(_test_onebot_private_list_failure_returns_empty, "OneBot 好友列表查询失败返回空消息 ID")
    return tester
