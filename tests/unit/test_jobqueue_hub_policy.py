"""WebSocket JobQueue Hub 的鉴权、配额与协议上限测试。"""

import asyncio
import os
import time
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

from httpx_ws import aconnect_ws

from core.config.jobqueue import JobQueueConfig
from core.constants import PEER_SECRET_ENV
from core.queue.base import JobQueueBase
from core.queue.errors import RpcProtocolError
from core.queue.peer import PeerSelector
from core.queue.websocket import (
    MAX_PEER_CAPABILITIES,
    MAX_PEER_CAPABILITY_LENGTH,
    MAX_PEER_METADATA_BYTES,
    MAX_REQUEST_DEADLINE_HORIZON,
    WebSocketHub,
    WebSocketJobQueueBackend,
    WebSocketProtocolError,
    WebSocketSettings,
    _identity_from_wire,
    _request_from_wire,
)
from core.tester import Tester, func_case

TOKEN = "hub-policy-token"


@asynccontextmanager
async def _hub(allowed_peer_secrets: set[str] | None = None):
    hub = WebSocketHub(
        WebSocketSettings(
            url="ws://127.0.0.1:0/jobqueue",
            token=TOKEN,
            queue_size=64,
            command_timeout=1,
            heartbeat_seconds=1,
        ),
        allowed_peer_secrets,
    )
    await hub.start()
    try:
        yield hub
    finally:
        await hub.close()


@asynccontextmanager
async def _peer(hub: WebSocketHub, index: int, *, secret: str | None = None, service: str | None = None):
    settings = WebSocketSettings(
        url=hub.url,
        token=TOKEN,
        queue_size=64,
        command_timeout=1,
        heartbeat_seconds=1,
        peer_secret=secret,
    )

    class PolicyPeer(JobQueueBase):
        name = f"POLICY-{index}-{uuid4()}"
        POLL_INTERVAL_SECONDS = 0.001
        backend = WebSocketJobQueueBackend(settings)

    PolicyPeer.configure_peer(role="test", service=service or f"policy-service-{index}", node_id=f"policy-node-{index}")
    poller = asyncio.create_task(PolicyPeer.check_job_queue())
    try:
        await PolicyPeer.wait_ready(timeout=2)
    except BaseException:
        poller.cancel()
        await asyncio.gather(poller, return_exceptions=True)
        raise
    try:
        yield PolicyPeer
    finally:
        if PolicyPeer.backend.ready:
            await PolicyPeer.begin_shutdown()
        await asyncio.gather(PolicyPeer.cancel_process_tasks(), return_exceptions=True)
        poller.cancel()
        await asyncio.gather(poller, return_exceptions=True)


async def _eventually(predicate, timeout: float = 2) -> bool:
    try:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.01)
        return True
    except TimeoutError:
        return False


def _wire_request(deadline: float) -> dict:
    return {
        "task_id": str(uuid4()),
        "target": "target-peer",
        "method": "policy.method",
        "payload": None,
        "deadline": deadline,
        "version": 2,
        "source_peer_id": None,
        "correlation_id": None,
        "message_kind": "rpc",
        "expects_response": True,
        "caller_traceback": None,
    }


def _wire_identity(**overrides) -> dict:
    value = {"peer_id": "policy-peer", "role": "client", "service": "policy", "metadata": {}}
    value.update(overrides)
    return value


def _test_settings_read_daemon_issued_credential():
    with (
        patch.object(JobQueueConfig, "jobqueue_websocket_mode", "embedded"),
        patch.object(JobQueueConfig, "jobqueue_websocket_url", "ws://127.0.0.1:8765/jobqueue"),
        patch("core.config.jobqueue.JobQueueSecretConfig.jobqueue_websocket_token", TOKEN),
        patch.dict(os.environ, {PEER_SECRET_ENV: "issued-credential"}),
    ):
        settings = WebSocketSettings.from_config()
    return settings.peer_secret == "issued-credential"


def _test_identity_limits():
    _identity_from_wire(_wire_identity())
    oversized = _wire_identity(metadata={"blob": "x" * (MAX_PEER_METADATA_BYTES + 1)})
    too_many_capabilities = _wire_identity(capabilities=["c"] * (MAX_PEER_CAPABILITIES + 1))
    long_capability = _wire_identity(capabilities=["c" * (MAX_PEER_CAPABILITY_LENGTH + 1)])
    for value in (oversized, too_many_capabilities, long_capability):
        try:
            _identity_from_wire(value)
        except WebSocketProtocolError:
            continue
        return False
    return True


def _test_request_deadline_horizon():
    _request_from_wire(_wire_request(time.time() + MAX_REQUEST_DEADLINE_HORIZON - 60))
    try:
        _request_from_wire(_wire_request(time.time() + MAX_REQUEST_DEADLINE_HORIZON + 600))
    except WebSocketProtocolError:
        return True
    return False


async def _test_hub_requires_a_peer_credential():
    async with _hub({"valid-credential"}) as hub:
        try:
            async with _peer(hub, 1, secret="invalid-credential"):
                return False
        except (RpcProtocolError, TimeoutError, asyncio.TimeoutError):
            pass
        async with _peer(hub, 2, secret="valid-credential") as peer:
            return hub.connections.get(peer.name) is not None


async def _test_hub_rejects_a_reused_credential():
    async with _hub({"shared-credential"}) as hub:
        async with _peer(hub, 1, secret="shared-credential"):
            try:
                async with _peer(hub, 2, secret="shared-credential"):
                    return False
            except (RpcProtocolError, TimeoutError, asyncio.TimeoutError):
                pass
        # 首个连接退出后 Hub 才释放凭据绑定，重连同凭据必须重新可用。
        if not await _eventually(lambda: "shared-credential" not in hub._secret_bindings):
            return False
        async with _peer(hub, 3, secret="shared-credential") as peer:
            return hub.connections.get(peer.name) is not None


async def _test_hub_rejects_browser_origin():
    async with _hub() as hub:
        try:
            async with aconnect_ws(hub.url, headers={"origin": "https://hostile.example"}):
                return False
        except Exception:
            return True


async def _test_hub_limits_outstanding_deliveries():
    async with _hub() as hub:
        async with _peer(hub, 1) as caller, _peer(hub, 2) as receiver:
            receiver.pause_event.clear()
            try:
                with patch("core.queue.websocket.MAX_HUB_DELIVERIES_PER_SOURCE", 1):
                    first = await caller.emit_signal(
                        "policy.pending", None, PeerSelector.peer(receiver.name), timeout=5
                    )
                    second = await caller.emit_signal(
                        "policy.pending", None, PeerSelector.peer(receiver.name), timeout=5
                    )
            finally:
                receiver.pause_event.set()
            return receiver.name in first.deliveries and receiver.name in second.errors


async def _test_hub_releases_abandoned_delivery_budget():
    async with _hub() as hub:
        async with _peer(hub, 1) as caller, _peer(hub, 2) as receiver:
            receiver.pause_event.clear()
            try:
                with patch("core.queue.websocket.MAX_HUB_DELIVERIES_PER_SOURCE", 1):
                    accepted = await caller.emit_signal(
                        "policy.pending", None, PeerSelector.peer(receiver.name), timeout=5
                    )
                    rejected = await caller.emit_signal(
                        "policy.pending", None, PeerSelector.peer(receiver.name), timeout=5
                    )
                    async with hub._lock:
                        for task_id in list(hub.deliveries):
                            hub._drop_delivery_locked(task_id)
                    recovered = await caller.emit_signal(
                        "policy.pending", None, PeerSelector.peer(receiver.name), timeout=5
                    )
            finally:
                receiver.pause_event.set()
            return (
                receiver.name in accepted.deliveries
                and receiver.name in rejected.errors
                and receiver.name in recovered.deliveries
            )


@func_case
async def test_jobqueue_hub_policy(tester: Tester):
    """JobQueue WebSocket Hub: 协议上限与身份约束测试"""
    await tester.test(_test_settings_read_daemon_issued_credential, "从环境读取守护进程下发的凭据")
    await tester.test(_test_identity_limits, "Peer 身份元数据与能力上限测试")
    await tester.test(_test_request_deadline_horizon, "RPC 请求 deadline 上限测试")
    await tester.test(_test_hub_requires_a_peer_credential, "Hub 校验 Peer 凭据测试")
    await tester.test(_test_hub_rejects_a_reused_credential, "Hub 拒绝重复使用 Peer 凭据测试")
    await tester.test(_test_hub_rejects_browser_origin, "Hub 拒绝浏览器来源测试")
    await tester.test(_test_hub_limits_outstanding_deliveries, "Hub 限制单来源在途投递测试")
    await tester.test(_test_hub_releases_abandoned_delivery_budget, "Hub 释放在途投递配额测试")

    return tester
