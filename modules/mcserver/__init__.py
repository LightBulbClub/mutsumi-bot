import asyncio
import ipaddress
import socket
from typing import Annotated

from core.builtins.bot import Bot
from core.builtins.message.internal import I18NContext
from core.component import module
from core.config.core import CoreConfig
from core.types import Param
from core.utils.dirty_check import check
from .server import query_java_server, query_bedrock_server

s = module(
    "mcserver",
    alias="server",
    developers=["_LittleC_", "OasisAkari", "DoroWolf"],
    doc=True,
)


@s.command(
    "<address:port> [-r] [-p] {{I18N:server.help}}",
    options_desc={"-r": "{I18N:server.help.option.r}", "-p": "{I18N:server.help.option.p}"},
)
async def _(
    msg: Bot.MessageSession,
    server_address: Annotated[str, Param("<address:port>")],
    raw: Annotated[bool, Param("-r")] = False,
    showplayer: Annotated[bool, Param("-p")] = False,
):
    if await check_local_address(server_address):
        await msg.finish(I18NContext("server.message.local_address"))

    java_task = asyncio.create_task(query_java_server(server_address, raw, showplayer))
    bedrock_task = asyncio.create_task(query_bedrock_server(server_address, raw))

    sent = False
    for coro in asyncio.as_completed([java_task, bedrock_task]):
        result = await coro
        if result:
            checked = await check(result.split("\n"), session=msg)
            content = "\n".join(x["content"] for x in checked)
            await msg.send_message(content.strip())
            sent = True

    if not sent:
        await msg.finish(I18NContext("server.message.not_found"))


def _extract_host(server_address: str) -> str:
    value = server_address.strip()
    if value.startswith("["):
        end = value.find("]")
        return value[1:end] if end != -1 else value[1:]
    if value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast


async def check_local_address(server_address: str) -> bool:
    """判断目标是否解析到非公网地址。

    :param server_address: 用户给出的 ``host:port``。
    :return: 是否命中本机、内网或保留地址；主机名无法解析时返回 False。
    """
    if CoreConfig.allow_request_private_ip:
        return False

    host = _extract_host(server_address)
    if not host:
        return True

    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            infos = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM),
                timeout=5,
            )
        except (OSError, UnicodeError, ValueError, TimeoutError):
            return False
        addresses = set()
        for info in infos:
            try:
                addresses.add(ipaddress.ip_address(info[4][0]))
            except ValueError:
                continue

    if not addresses:
        return False
    return any(not _is_public_address(address) for address in addresses)
