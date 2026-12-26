"""core.builtins.message: KE 媒体路径与远程图片下载的安全约束测试。"""

from unittest.mock import patch

from tenacity import RetryError

import core.builtins.message.elements as web_elements
from core.builtins.message.chain import _ke_media_path_allowed, match_kecode
from core.builtins.message.elements import ImageElement
from core.tester import Tester, func_case


def _test_kecode_rejects_local_media_outside_project():
    rejected = [
        "/etc/passwd",
        "../../../etc/passwd",
        "file:///etc/passwd",
        "ftp://example.com/a.png",
        "config/config.toml",
        "data/private/web/.password",
    ]
    for path in rejected:
        if match_kecode(f"[KE:image,path={path}]").values:
            return False
        if match_kecode(f"[KE:audio,path={path}]").values:
            return False
        if match_kecode(f"[KE:video,path={path}]").values:
            return False
    return True


def _test_kecode_keeps_inline_image_data():
    return _ke_media_path_allowed("base64://aW1hZ2U=") and _ke_media_path_allowed("data:image/png;base64,aW1hZ2U=")


def _test_kecode_card_pic_url_is_checked():
    local_card = match_kecode("[KE:card,title=probe,pic_url=/etc/passwd]").values
    remote_card = match_kecode("[KE:card,title=probe,pic_url=https://example.com/probe.png]").values
    return (
        len(local_card) == 1
        and local_card[0].pic_url is None
        and len(remote_card) == 1
        and remote_card[0].pic_url == "https://example.com/probe.png"
    )


def _test_kecode_keeps_project_and_remote_media():
    local = match_kecode("[KE:image,path=cache/probe.png]").values
    remote = match_kecode("[KE:image,path=https://example.com/probe.png]").values
    return (
        len(local) == 1
        and isinstance(local[0], ImageElement)
        and local[0].path == "cache/probe.png"
        and len(remote) == 1
        and isinstance(remote[0], ImageElement)
        and remote[0].path == "https://example.com/probe.png"
    )


class _ClientReached(Exception):
    """客户端一旦被构造即说明私网校验已放行。"""


class _RejectingClient:
    def __init__(self, *args, **kwargs):
        raise _ClientReached


def _client_reached(exc: Exception) -> bool:
    if isinstance(exc, _ClientReached):
        return True
    return isinstance(exc, RetryError) and isinstance(exc.last_attempt.exception(), _ClientReached)


async def _noop_private_ip_check(url: str) -> None:
    return None


async def _test_image_element_blocks_private_url():
    with patch.object(web_elements.httpx, "AsyncClient", _RejectingClient):
        try:
            await ImageElement.assign("http://127.0.0.1:8000/probe.png").get_image()
        except Exception as exc:
            return not _client_reached(exc)
        return False


async def _test_image_element_allows_public_url():
    with (
        patch.object(web_elements, "private_ip_check", _noop_private_ip_check),
        patch.object(web_elements.httpx, "AsyncClient", _RejectingClient),
    ):
        try:
            await ImageElement.assign("https://example.com/probe.png").get_image()
        except Exception as exc:
            return _client_reached(exc)
        return False


@func_case
async def test_ke_media_path_policy(tester: Tester):
    """core.builtins.message: KE 媒体路径安全约束测试"""
    await tester.test(_test_kecode_rejects_local_media_outside_project, "拒绝项目目录外的本地媒体路径")
    await tester.test(_test_kecode_keeps_project_and_remote_media, "保留项目内与远程媒体路径")
    await tester.test(_test_kecode_keeps_inline_image_data, "保留内联图片数据")
    await tester.test(_test_kecode_card_pic_url_is_checked, "卡片图片路径受同一限制")

    return tester


@func_case
async def test_image_element_private_ip_guard(tester: Tester):
    """core.builtins.message: 远程图片下载私网校验测试"""
    await tester.test(_test_image_element_blocks_private_url, "拒绝下载私网地址图片")
    await tester.test(_test_image_element_allows_public_url, "允许下载公网地址图片")

    return tester
