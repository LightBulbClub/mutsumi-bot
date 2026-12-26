"""bots.web.context 单元测试 - 消息元素序列化。"""

import importlib
from types import SimpleNamespace

from core.builtins.message.elements import ActionTextElement, I18NContextElement, PlainElement
from core.i18n import Locale
from core.tester import Tester, func_case

# 包级 __init__ 会导入同名的子模块成员，须按模块名取回。
web_context = importlib.import_module("bots.web.context")


def _session_stub():
    return SimpleNamespace(locale=Locale("zh_cn"))


async def _test_serialize_action_text_with_i18n_text():
    payload = await web_context._serialize_element(
        ActionTextElement.assign(I18NContextElement.assign("message.list")),
        _session_stub(),
    )
    translated = Locale("zh_cn").t("message.list")
    return (
        payload is not None
        and payload["type"] == "action_text"
        and payload["content"] == translated
        and payload["show"] == translated
    )


async def _test_serialize_action_text_with_plain_text():
    payload = await web_context._serialize_element(
        ActionTextElement.assign(PlainElement.assign("~help"), show="帮助"),
        _session_stub(),
    )
    return payload is not None and payload["content"] == "~help" and payload["show"] == "帮助"


async def _test_serialize_action_text_with_i18n_show():
    payload = await web_context._serialize_element(
        ActionTextElement.assign("~help", show=I18NContextElement.assign("message.list")),
        _session_stub(),
    )
    return (
        payload is not None and payload["content"] == "~help" and payload["show"] == Locale("zh_cn").t("message.list")
    )


@func_case
async def test_webui_context_serialization(tester: Tester):
    """bots.web.context: 消息元素序列化测试"""
    await tester.test(_test_serialize_action_text_with_i18n_text, "多语言指令操作元素序列化测试")
    await tester.test(_test_serialize_action_text_with_plain_text, "纯文本指令操作元素序列化测试")
    await tester.test(_test_serialize_action_text_with_i18n_show, "多语言展示文本序列化测试")

    return tester
