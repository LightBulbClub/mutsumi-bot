import asyncio
import base64
import hashlib
import os
import string
from datetime import datetime, timedelta, UTC
from urllib.parse import urlsplit

import jwt
import orjson
import pyotp
from cryptography.fernet import Fernet
from fastapi import HTTPException, Request, WebSocket
from fastapi.responses import Response
from jwt.exceptions import ExpiredSignatureError

from bots.web.client import allow_origins, app, enable_https, get_client_ip, jwt_secret, limiter, ph
from bots.web.config import WebConfig
from bots.web.password_state import PASSWORD_PATH, sync_password_state
from core.database.models import MaliciousLoginRecords
from core.logger import Logger
from core.utils.random import SecureRandom

from .notifications import notify_security_event, register_device

LOGIN_BLOCK_DURATION = 3600
TOKEN_LIFETIME = timedelta(hours=24)
AUTH_COOKIE_NAME = "deviceToken"
_password_lock = asyncio.Lock()


_totp_fernet_key = base64.urlsafe_b64encode(hashlib.sha256(jwt_secret.encode()).digest())
_totp_cipher = Fernet(_totp_fernet_key)

TOTP_ISSUER = "AkariBot"


def _read_password_data() -> dict | None:
    if not PASSWORD_PATH.exists():
        return None
    with open(PASSWORD_PATH, "rb") as f:
        return orjson.loads(f.read())


async def _write_password_data(data: dict) -> None:
    PASSWORD_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = PASSWORD_PATH.with_name(f"{PASSWORD_PATH.name}.{os.getpid()}.tmp")
    try:
        # 文件含密码哈希与 2FA 密钥，按仅属主可读写创建并以原子替换落盘。
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(orjson.dumps(data))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, PASSWORD_PATH)
    finally:
        tmp_path.unlink(missing_ok=True)
    try:
        await sync_password_state(PASSWORD_PATH)
    except Exception:
        # 密码文件已落盘，状态记录失败不应使写入请求失败。
        Logger.exception("[WebUI] Failed to sync password state: ")


def _is_2fa_enabled(password_data: dict | None) -> bool:
    return bool(password_data and password_data.get("totp_enabled") and password_data.get("totp_secret"))


def _get_totp(password_data: dict | None) -> pyotp.TOTP | None:
    if password_data is None or not _is_2fa_enabled(password_data):
        return None
    try:
        decrypted = _totp_cipher.decrypt(password_data["totp_secret"].encode()).decode()
        return pyotp.TOTP(decrypted)
    except Exception:
        Logger.warning("[WebUI] Failed to decrypt TOTP secret")
        return None


def _generate_backup_codes(count: int = 8) -> list[str]:
    codes = []
    for _ in range(count):
        code = "-".join(SecureRandom.randstr(4, string.ascii_uppercase + string.digits) for _ in range(2))
        codes.append(code)
    return codes


def _hash_backup_code(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def _verify_backup_code(password_data: dict, code: str) -> bool:
    backup_codes = password_data.get("backup_codes", [])
    if not backup_codes:
        return False
    hashed = _hash_backup_code(code)
    if hashed in backup_codes:
        backup_codes.remove(hashed)
        password_data["backup_codes"] = backup_codes
        return True
    return False


async def _notify_security_event(event: str, request: Request, ip: str) -> None:
    await notify_security_event(event, ip=ip, user_agent=request.headers.get("user-agent", ""))


login_max_attempt = WebConfig.login_max_attempt
FAILED_ATTEMPT_WINDOW = 600
# 失败记录以请求方地址为键，来源数量不受限；超出上限时淘汰最旧记录，避免内存无限增长。
MAX_TRACKED_CLIENT_IPS = 4096
login_failed_attempts: dict[str, list[datetime]] = {}


def _record_login_failure(ip: str) -> int:
    """登记一次失败的凭据校验，返回窗口内该来源的失败次数。

    :param ip: 请求方地址。
    :return: 最近 ``FAILED_ATTEMPT_WINDOW`` 秒内的失败次数。
    """
    now = datetime.now(UTC)
    attempts = [t for t in login_failed_attempts.get(ip, ()) if (now - t).total_seconds() < FAILED_ATTEMPT_WINDOW]
    attempts.append(now)
    login_failed_attempts[ip] = attempts
    if len(login_failed_attempts) > MAX_TRACKED_CLIENT_IPS:
        _shrink_login_failures(now)
    return len(attempts)


def _shrink_login_failures(now: datetime) -> None:
    cutoff = now - timedelta(seconds=FAILED_ATTEMPT_WINDOW)
    for ip in [key for key, attempts in login_failed_attempts.items() if not attempts or attempts[-1] < cutoff]:
        login_failed_attempts.pop(ip, None)
    while len(login_failed_attempts) > MAX_TRACKED_CLIENT_IPS:
        oldest = min(login_failed_attempts, key=lambda key: login_failed_attempts[key][-1])
        login_failed_attempts.pop(oldest, None)


async def _raise_if_login_blocked(ip: str, attempts_count: int) -> None:
    if attempts_count <= login_max_attempt:
        return
    now = datetime.now(UTC)
    await MaliciousLoginRecords.create(ip_address=ip, blocked_until=now + timedelta(seconds=LOGIN_BLOCK_DURATION))
    login_failed_attempts.pop(ip, None)
    Logger.warning(f"[WebUI] {ip} has been blocked due to excessive login failures.")
    raise HTTPException(status_code=429, detail="This IP has been blocked")


async def _verify_password(password_hash: str, password: str) -> None:
    # Argon2 校验为 CPU 密集操作，放在事件循环内会阻塞全部请求。
    await asyncio.to_thread(ph.verify, password_hash, password)


async def _hash_password(password: str) -> str:
    return await asyncio.to_thread(ph.hash, password)


def decode_token(token: str) -> dict:
    """校验并解码访问令牌。

    :param token: JWT 字符串。
    :return: 令牌负载。
    :raise ExpiredSignatureError: 令牌过期或已被密码变更吊销。
    :raise jwt.PyJWTError: 令牌无效。
    """
    payload = jwt.decode(token, jwt_secret, algorithms=["HS256"], options={"require": ["exp", "iat"]})
    if PASSWORD_PATH.exists():
        with open(PASSWORD_PATH, "rb") as f:
            last_updated = orjson.loads(f.read()).get("last_updated")

        if last_updated and payload["iat"] < last_updated:
            raise ExpiredSignatureError

    return payload


def verify_jwt(request: Request):
    auth = request.headers.get("authorization")
    if not auth or not auth[:7] == "Bearer ":
        raise HTTPException(status_code=401)
    auth_token = auth[7:]

    try:
        return {"payload": decode_token(auth_token)}

    except ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid token")


def _websocket_origin_allowed(websocket: WebSocket) -> bool:
    # 浏览器不把 CORS 应用于 WebSocket，须自行比对来源，否则任意页面都能借用本机登录态。
    origin = websocket.headers.get("origin")
    if not origin:
        # 非浏览器客户端不发送 Origin，交由令牌与本机来源判定。
        return True
    if "*" in allow_origins or origin in allow_origins:
        return True
    host = websocket.headers.get("host")
    return bool(host) and urlsplit(origin).netloc == host


def _websocket_token(websocket: WebSocket) -> str | None:
    # 浏览器无法为 WebSocket 握手附加请求头，登录时写入的同源 Cookie 与显式查询参数是可用凭据。
    return websocket.query_params.get("token") or websocket.cookies.get(AUTH_COOKIE_NAME)


def websocket_authorized(websocket: WebSocket) -> bool:
    """判断 WebSocket 握手是否允许建立。

    :param websocket: 待握手的连接。
    :return: 是否允许连接。
    """
    if not _websocket_origin_allowed(websocket):
        return False
    token = _websocket_token(websocket)
    if token:
        try:
            decode_token(token)
        except Exception:
            return False
        return True
    # 设置密码后必须提供有效凭据；未设置密码时控制台保持可用。
    return not PASSWORD_PATH.exists()


def _set_auth_cookie(response: Response, token: str, *, max_age: int | None = None) -> None:
    # 浏览器无法为 WebSocket 握手附加 Authorization 头，须由同源 Cookie 提供凭据。
    if max_age is None:
        max_age = int(TOKEN_LIFETIME.total_seconds())
    response.set_cookie(
        AUTH_COOKIE_NAME,
        token,
        max_age=max(1, max_age),
        httponly=True,
        samesite="lax",
        secure=enable_https,
        path="/",
    )


@app.get("/api/verify")
@limiter.limit("10/minute")
async def verify_token(request: Request, response: Response):
    payload = verify_jwt(request)
    # 已有的 localStorage 令牌在此同步写入 Cookie，使 WebSocket 无需重新登录即可鉴权。
    token = (request.headers.get("authorization") or "")[len("Bearer ") :]
    if token:
        token_payload = payload.get("payload", {})
        expires_at = token_payload.get("exp")
        remaining = (
            int(expires_at - datetime.now(UTC).timestamp())
            if isinstance(expires_at, (int, float))
            else int(TOKEN_LIFETIME.total_seconds())
        )
        _set_auth_cookie(response, token, max_age=remaining)
    return payload


@app.post("/api/login")
@limiter.limit("10/minute")
async def auth(request: Request, response: Response):
    ip = get_client_ip(request)
    if await MaliciousLoginRecords.check_blocked(ip):
        raise HTTPException(status_code=429, detail="This IP has been blocked")

    try:
        jwt_token: str | None = None
        failure_kind: str | None = None
        async with _password_lock:
            if not PASSWORD_PATH.exists():
                payload = {
                    "exp": datetime.now(UTC) + TOKEN_LIFETIME,
                    "iat": datetime.now(UTC),
                    "iss": "auth-api",
                }
                jwt_token = jwt.encode(payload, jwt_secret, algorithm="HS256")
                _set_auth_cookie(response, jwt_token)
            else:
                body = await request.json()
                password = body.get("password", "")

                if len(password) == 0:
                    raise HTTPException(status_code=401, detail="Require password")

                with open(PASSWORD_PATH, "rb") as file:
                    password_data = orjson.loads(file.read())

                try:
                    await _verify_password(password_data.get("password", ""), password)
                except Exception:
                    failure_kind = "password"
                else:
                    if _is_2fa_enabled(password_data):
                        totp_code = body.get("totp_code", "")
                        backup_code = body.get("backup_code", "")

                        if backup_code:
                            # 使用 backup code 替代 TOTP 通过 2FA
                            if not _verify_backup_code(password_data, backup_code):
                                failure_kind = "backup_code"
                            else:
                                # 持久化已消耗的 backup code
                                await _write_password_data(password_data)
                        else:
                            if not totp_code:
                                raise HTTPException(status_code=401, detail="2FA code required")

                            totp = _get_totp(password_data)
                            if totp is None or not totp.verify(totp_code, valid_window=1):
                                failure_kind = "totp"
                    if failure_kind is None:
                        login_failed_attempts.pop(ip, None)
                        payload = {
                            "exp": datetime.now(UTC) + TOKEN_LIFETIME,
                            "iat": datetime.now(UTC),
                            "iss": "auth-api",
                        }
                        jwt_token = jwt.encode(payload, jwt_secret, algorithm="HS256")
                        _set_auth_cookie(response, jwt_token)

        if failure_kind is not None:
            attempts_count = _record_login_failure(ip)
            await _raise_if_login_blocked(ip, attempts_count)
            if failure_kind == "password":
                if attempts_count >= 3:
                    await asyncio.sleep(min(attempts_count - 2, 5))
                Logger.warning(f"[WebUI] {ip} login failed.")
                raise HTTPException(status_code=403, detail="Invalid password")
            if failure_kind == "backup_code":
                Logger.warning(f"[WebUI] {ip} login failed: invalid backup code.")
                raise HTTPException(status_code=403, detail="Invalid backup code")
            Logger.warning(f"[WebUI] {ip} 2FA verification failed.")
            raise HTTPException(status_code=403, detail="Invalid 2FA code")

        user_agent = request.headers.get("user-agent", "")
        if await register_device(user_agent, ip):
            await notify_security_event("new_device_login", ip=ip, user_agent=user_agent)

        assert jwt_token is not None
        Logger.info(f"[WebUI] {ip} login successfully.")
        return {"data": jwt_token}

    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")


@app.put("/api/password")
@limiter.limit("5/minute")
async def change_password(request: Request, response: Response):
    ip = get_client_ip(request)
    try:
        verify_jwt(request)

        body = await request.json()
        new_password = body.get("new_password", "")
        password = body.get("password", "")

        changed_event = ""
        async with _password_lock:
            if not PASSWORD_PATH.exists():
                if new_password == "":
                    raise HTTPException(status_code=400, detail="New password required")

                password_data = {
                    "password": await _hash_password(new_password),
                    "last_updated": datetime.now().timestamp(),
                }
                await _write_password_data(password_data)
                response.delete_cookie(AUTH_COOKIE_NAME)
                changed_event = "password_set"
            else:
                with open(PASSWORD_PATH, "rb") as file:
                    password_data = orjson.loads(file.read())

                try:
                    await _verify_password(password_data.get("password", ""), password)
                except Exception:
                    raise HTTPException(status_code=401, detail="Invalid password")

                if _is_2fa_enabled(password_data):
                    totp_code = body.get("totp_code", "")
                    backup_code = body.get("backup_code", "")

                    if backup_code:
                        # 使用 backup code 替代 TOTP 通过 2FA
                        if not _verify_backup_code(password_data, backup_code):
                            attempts_count = _record_login_failure(ip)
                            await _raise_if_login_blocked(ip, attempts_count)
                            Logger.warning(f"[WebUI] {ip} login failed: invalid backup code.")
                            raise HTTPException(status_code=403, detail="Invalid backup code")
                        # 持久化已消耗的 backup code
                        await _write_password_data(password_data)
                    else:
                        if not totp_code:
                            raise HTTPException(status_code=400, detail="2FA code required")
                        totp = _get_totp(password_data)
                        if totp is None or not totp.verify(totp_code, valid_window=1):
                            raise HTTPException(status_code=400, detail="Invalid 2FA code")

                password_data["password"] = await _hash_password(new_password)
                password_data["last_updated"] = datetime.now().timestamp()
                await _write_password_data(password_data)
                # 密码变更后旧令牌已被吊销，同步清除 WebSocket 凭据。
                response.delete_cookie(AUTH_COOKIE_NAME)
                changed_event = "password_changed"
        if changed_event == "password_set":
            await _notify_security_event("password_set", request, ip)
        else:
            Logger.info(f"[WebUI] {ip} has changed password.")
            await _notify_security_event("password_changed", request, ip)
        response.status_code = 205
        return response
    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")


@app.delete("/api/password")
@limiter.limit("5/minute")
async def clear_password(request: Request, response: Response):
    ip = get_client_ip(request)
    try:
        verify_jwt(request)

        body = await request.json()
        password = body.get("password", "")

        async with _password_lock:
            if not PASSWORD_PATH.exists():
                raise HTTPException(status_code=404, detail="Password not set")

            with open(PASSWORD_PATH, "rb") as file:
                password_data = orjson.loads(file.read())

            # 2FA 启用时不允许清除密码
            if _is_2fa_enabled(password_data):
                raise HTTPException(
                    status_code=400,
                    detail="Cannot clear password while 2FA is enabled. Please disable 2FA first.",
                )

            try:
                await _verify_password(password_data.get("password", ""), password)
            except Exception:
                raise HTTPException(status_code=401, detail="Invalid password")

            PASSWORD_PATH.unlink()
            await sync_password_state(PASSWORD_PATH)
            response.delete_cookie(AUTH_COOKIE_NAME)
        Logger.info(f"[WebUI] {ip} has deleted password.")
        await _notify_security_event("password_removed", request, ip)
        response.status_code = 205
        return response
    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")


@app.get("/api/password")
@limiter.limit("10/minute")
async def has_password(request: Request):
    return {"have_password": PASSWORD_PATH.exists()}


@app.get("/api/totp")
@limiter.limit("10/minute")
async def get_totp_status(request: Request):
    try:
        verify_jwt(request)
        password_data = _read_password_data()
        return {"enabled": _is_2fa_enabled(password_data)}
    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")


@app.post("/api/totp/setup")
@limiter.limit("5/minute")
async def setup_totp(request: Request):
    try:
        verify_jwt(request)

        if not PASSWORD_PATH.exists():
            raise HTTPException(status_code=400, detail="Password not set")

        secret = pyotp.random_base32()
        totp = pyotp.TOTP(secret)
        uri = totp.provisioning_uri(name="AkariBot", issuer_name=TOTP_ISSUER)

        Logger.info(f"[WebUI] {get_client_ip(request)} requested 2FA setup.")
        return {"secret": secret, "uri": uri}
    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")


@app.post("/api/totp/enable")
@limiter.limit("5/minute")
async def enable_totp(request: Request):
    ip = get_client_ip(request)
    try:
        verify_jwt(request)

        if not PASSWORD_PATH.exists():
            raise HTTPException(status_code=400, detail="Password not set")

        body = await request.json()
        secret = body.get("secret", "")
        code = body.get("code", "")

        if not secret or not code:
            raise HTTPException(status_code=400, detail="Secret and code are required")

        totp = pyotp.TOTP(secret)
        if not totp.verify(code, valid_window=1):
            Logger.warning(f"[WebUI] {ip} 2FA enable failed: invalid TOTP code.")
            raise HTTPException(status_code=400, detail="Invalid TOTP code")

        backup_codes = _generate_backup_codes()
        async with _password_lock:
            password_data = _read_password_data()
            if password_data is None:
                raise HTTPException(status_code=400, detail="Password not set")

            encrypted_secret = _totp_cipher.encrypt(secret.encode()).decode()
            password_data["totp_secret"] = encrypted_secret
            password_data["totp_enabled"] = True
            password_data["backup_codes"] = [_hash_backup_code(c) for c in backup_codes]

            await _write_password_data(password_data)

        Logger.info(f"[WebUI] {ip} enabled 2FA.")
        await _notify_security_event("totp_enabled", request, ip)
        return {"message": "success", "backup_codes": backup_codes}
    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")


@app.post("/api/totp/backup-codes/reset")
@limiter.limit("5/minute")
async def reset_backup_codes(request: Request):
    ip = get_client_ip(request)
    try:
        verify_jwt(request)

        body = await request.json()
        password = body.get("password", "")
        totp_code = body.get("totp_code", "")
        backup_code = body.get("backup_code", "")

        if not password and not (totp_code or backup_code):
            raise HTTPException(status_code=400, detail="Password is required, and provide TOTP code or a backup code")

        async with _password_lock:
            password_data = _read_password_data()
            if password_data is None:
                raise HTTPException(status_code=400, detail="Password not set")

            if not _is_2fa_enabled(password_data):
                raise HTTPException(status_code=400, detail="2FA is not enabled")

            try:
                await _verify_password(password_data.get("password", ""), password)
            except Exception:
                raise HTTPException(status_code=401, detail="Invalid password")

            if backup_code:
                if not _verify_backup_code(password_data, backup_code):
                    Logger.warning(f"[WebUI] {ip} recovery codes reset failed: invalid backup code.")
                    raise HTTPException(status_code=400, detail="Invalid backup code")
            else:
                totp = _get_totp(password_data)
                if totp is None or not totp.verify(totp_code, valid_window=1):
                    Logger.warning(f"[WebUI] {ip} backup codes reset failed: invalid TOTP code.")
                    raise HTTPException(status_code=400, detail="Invalid TOTP code")

            backup_codes = _generate_backup_codes()
            password_data["backup_codes"] = [_hash_backup_code(c) for c in backup_codes]
            await _write_password_data(password_data)

        Logger.info(f"[WebUI] {ip} reset backup codes.")
        await _notify_security_event("backup_codes_reset", request, ip)
        return {"message": "success", "backup_codes": backup_codes}
    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")


@app.post("/api/totp/disable")
@limiter.limit("5/minute")
async def disable_totp(request: Request):
    ip = get_client_ip(request)

    try:
        verify_jwt(request)

        body = await request.json()

        password = body.get("password", "")
        totp_code = body.get("totp_code", "")
        backup_code = body.get("backup_code", "")

        if not password and not (totp_code or backup_code):
            raise HTTPException(status_code=400, detail="Password is required, and provide TOTP code or a backup code")

        async with _password_lock:
            password_data = _read_password_data()
            if password_data is None:
                raise HTTPException(status_code=400, detail="Password not set")

            if not _is_2fa_enabled(password_data):
                raise HTTPException(status_code=400, detail="2FA is not enabled")

            try:
                await _verify_password(password_data.get("password", ""), password)
            except Exception:
                raise HTTPException(status_code=401, detail="Invalid password")

            if backup_code:
                if not _verify_backup_code(password_data, backup_code):
                    Logger.warning(f"[WebUI] {ip} 2FA disable failed: invalid backup code.")
                    raise HTTPException(status_code=400, detail="Invalid backup code")
            else:
                totp = _get_totp(password_data)
                if totp is None or not totp.verify(totp_code, valid_window=1):
                    Logger.warning(f"[WebUI] {ip} 2FA disable failed: invalid TOTP code.")
                    raise HTTPException(status_code=400, detail="Invalid TOTP code")

            # 移除 2FA 数据，保留密码
            password_data.pop("totp_secret", None)
            password_data.pop("totp_enabled", None)
            password_data.pop("backup_codes", None)
            await _write_password_data(password_data)

        Logger.info(f"[WebUI] {ip} disabled 2FA.")
        await _notify_security_event("totp_disabled", request, ip)
        return {"message": "2FA disabled successfully"}
    except HTTPException as e:
        raise e
    except Exception:
        Logger.exception()
        raise HTTPException(status_code=400, detail="Bad request")
