"""Session state, shared caches, and HTTP transport for the MCP facade."""

import asyncio
import hashlib
import math
import os
import re
import threading
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Optional

import httpx

OFFICIAL_API = os.environ.get("HUAHUA_API_BASE", "https://api.huahuadaily.cn").strip().rstrip("/")

session: dict = {
    "token": os.environ.get("HUAHUA_AGENT_TOKEN", "").strip(),
    "base_url": OFFICIAL_API,
    "generation": 0,
}
request_token: ContextVar[Optional[str]] = ContextVar(
    "huahua_mcp_request_token",
    default=None,
)

http_client: Optional[httpx.AsyncClient] = None
http_client_lock = threading.Lock()

portfolio_cache: dict = {"data": None, "ts": 0.0, "generation": -1}
PORTFOLIO_TTL = 30
download_lock: Optional[asyncio.Lock] = None
download_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def get_client() -> httpx.AsyncClient:
    global http_client
    with http_client_lock:
        is_closed = bool(getattr(http_client, "is_closed", False)) if http_client is not None else True
        if http_client is None or is_closed:
            http_client = httpx.AsyncClient(
                timeout=30,
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=10,
                    keepalive_expiry=30,
                ),
            )
    return http_client


def get_download_lock() -> asyncio.Lock:
    global download_lock, download_lock_loop
    loop = asyncio.get_running_loop()
    if download_lock is None or download_lock_loop is not loop:
        download_lock = asyncio.Lock()
        download_lock_loop = loop
    return download_lock


def clear_session_caches() -> None:
    """Clear data tied to the current token/base URL."""
    session["generation"] = int(session.get("generation") or 0) + 1
    portfolio_cache["data"] = None
    portfolio_cache["ts"] = 0.0
    portfolio_cache["generation"] = -1


def bind_request_token(token: str) -> Token:
    """Bind one remote Bearer token to the current async request context."""
    return request_token.set(token)


def reset_request_token(context_token: Token) -> None:
    request_token.reset(context_token)


def active_token() -> str:
    return (request_token.get() or session["token"]).strip()


def request_generation() -> int:
    """Return an opaque cache generation without retaining the remote token."""
    remote_token = request_token.get()
    if remote_token:
        digest = hashlib.sha256(remote_token.encode()).digest()
        return int.from_bytes(digest, "big")
    return int(session.get("generation") or 0)


def require_token() -> None:
    if not active_token():
        raise ValueError(
            "未配置 Agent Token。请在 MCP server env 中设置 HUAHUA_AGENT_TOKEN"
            "，或调用 set_token 工具。"
            "Agent Token 需在 App 设置页 →「Agent 访问令牌」中生成（PRO 会员专属）。"
        )


def headers() -> dict:
    token = active_token()
    return {"Authorization": f"AgentToken {token}"} if token else {}


def request_context() -> tuple[dict, int]:
    """Capture auth headers and the session generation as one request context."""
    return headers(), request_generation()


def assert_session_generation(generation: int) -> None:
    if request_generation() != generation:
        raise RuntimeError("Agent Token 已在请求期间变更，请重试")


def url(path: str) -> str:
    return f"{session['base_url']}{path}"


_AUTH_DETAIL_LIMIT = 200
_SAFE_DETAIL_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_RETRY_AFTER_MAX_SECONDS = 3600
_token_rejected_hook: Optional[Callable[[str], None]] = None


class RateLimitedError(RuntimeError):
    """Backend 429 with the server-advised wait in whole seconds (if any)."""

    def __init__(self, message: str, retry_after_seconds: Optional[int]):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
        self.retryAfterSeconds = retry_after_seconds


def set_token_rejected_hook(hook: Optional[Callable[[str], None]]) -> None:
    """Register a callback run with the active token after a backend 401.

    The hosted MCP uses it to evict its cached "token is valid" verdict.
    """
    global _token_rejected_hook
    _token_rejected_hook = hook


def _notify_token_rejected() -> None:
    hook = _token_rejected_hook
    token = active_token()
    if hook is None or not token:
        return
    try:
        hook(token)
    except Exception:  # nosec B110 - cache eviction must never mask the 401
        pass


def _parse_retry_after(value: Optional[str]) -> Optional[int]:
    """Parse ``Retry-After`` as delta-seconds or an HTTP-date (RFC 9110)."""
    text = str(value or "").strip()
    if not text:
        return None
    seconds: Optional[float] = None
    if text.isdigit():
        seconds = float(text)
    else:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = (moment - datetime.now(timezone.utc)).total_seconds()
    return max(0, min(_RETRY_AFTER_MAX_SECONDS, math.ceil(seconds)))


def _raise_rate_limited(response: httpx.Response) -> None:
    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
    if retry_after is None:
        message = "请求过于频繁，请稍后重试（retryAfterSeconds=null）。"
    else:
        message = (
            f"请求过于频繁，请在 {retry_after} 秒后重试"
            f"（retryAfterSeconds={retry_after}）。"
        )
    raise RateLimitedError(message, retry_after)


def _is_scope_denial(detail: str) -> bool:
    return "无权访问该接口" in detail or "scope" in detail.lower()


def _is_membership_denial(detail: str) -> bool:
    return any(marker in detail for marker in ("会员", "PRO", "Pro", "VIP"))


def _raise_auth_error(response: httpx.Response) -> None:
    status_code = response.status_code
    if status_code == 429:
        _raise_rate_limited(response)
    if status_code not in {401, 403}:
        return
    detail = _safe_response_detail(response)[:_AUTH_DETAIL_LIMIT]
    if status_code == 401:
        _notify_token_rejected()
        if "密码已修改" in detail:
            raise ValueError(
                "账号密码已修改，此前创建的 Agent Token 已被撤销："
                "请在 App 重新创建 Agent Token 并更新 MCP 配置。"
                f"（服务器：{detail}）"
            )
        suffix = f"（服务器：{detail}）" if detail else ""
        raise ValueError(
            f"Agent Token 无效或已过期，请在 App 重新生成并更新配置。{suffix}"
        )
    path = response.request.url.path
    if detail and _is_scope_denial(detail):
        raise ValueError(
            "Agent Token 权限范围（scope）不足，不是会员问题："
            f"请在 App 重新创建包含该接口所需 scope 的 Token。（服务器：{detail}）"
        )
    if detail and _is_membership_denial(detail):
        raise ValueError(
            "账号会员等级不足，不是 Token scope 问题："
            f"请确认账号已开通所需会员（Agent Token 需 PRO 会员）。（服务器：{detail}）"
        )
    if path == "/api/quant/strategy-context":
        raise ValueError(
            "无权读取量化策略上下文：请确认账号为 PRO 会员，"
            "且 Agent Token 包含 quant:read scope。"
        )
    if path == "/api/agent/messages":
        raise ValueError(
            "无权写入个人报告：请确认账号为 PRO 会员，且 Agent Token 有效。"
        )
    suffix = f"（服务器：{detail}）" if detail else ""
    raise ValueError(f"无访问权限，请确认 Agent Token 正确，且账号为 PRO 会员。{suffix}")


def _safe_structured_detail(detail: dict) -> str:
    """Expose only a machine code and its human message from a dict detail."""
    code = detail.get("code")
    message = detail.get("message")
    code = code if isinstance(code, str) and _SAFE_DETAIL_CODE.fullmatch(code) else ""
    message = " ".join(message.split())[:200] if isinstance(message, str) else ""
    if code and message:
        return f"{message}（{code}）"
    return code or message


def _safe_response_detail(response: httpx.Response) -> str:
    """Return an intentional API validation message without leaking arbitrary bodies."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, str):
        return " ".join(detail.split())[:500]
    if isinstance(detail, dict):
        # e.g. 503 {"code": "calendar_unavailable", "message": ..., "reason": ...};
        # ``reason`` may carry internal exception text and is never exposed.
        return _safe_structured_detail(detail)[:500]
    if isinstance(detail, list):
        messages = []
        for item in detail[:5]:
            if not isinstance(item, dict) or not isinstance(item.get("msg"), str):
                continue
            location = item.get("loc")
            prefix = ".".join(str(part) for part in location) if isinstance(location, list) else ""
            message = " ".join(item["msg"].split())
            messages.append(f"{prefix}: {message}" if prefix else message)
        return "；".join(messages)[:500]
    return ""


def _structured_503_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return _safe_structured_detail(detail) if isinstance(detail, dict) else ""


def _translate_transport_error(error: Exception) -> None:
    if isinstance(error, httpx.TimeoutException):
        raise RuntimeError("请求超时，请稍后重试。") from error
    if isinstance(error, httpx.HTTPStatusError):
        status_code = error.response.status_code
        request = error.response.request
        safe_validation_routes = {
            ("POST", "/api/agent/request"),
            ("POST", "/api/agent/import-reviews"),
            ("POST", "/api/quant/snapshots"),
            ("GET", "/api/quant/strategy-context"),
            ("GET", "/api/market/index-metrics"),
            ("GET", "/api/market/indices/latest"),
            ("GET", "/api/market/indices/timeline"),
            ("GET", "/api/market/indices/history"),
            ("POST", "/api/fund/profile/batch"),
            ("POST", "/api/fund/today-timeline/batch"),
        }
        if status_code == 429:
            _raise_rate_limited(error.response)
        if (request.method, request.url.path) in safe_validation_routes and status_code in {
            400, 409, 413, 422, 503,
        }:
            detail = _safe_response_detail(error.response)
        elif status_code == 503:
            # Structured service-unavailable contracts are safe on every route.
            detail = _structured_503_detail(error.response)
        else:
            detail = ""
        if detail:
            raise RuntimeError(f"服务器返回错误 {status_code}：{detail}") from error
        raise RuntimeError(f"服务器返回错误 {status_code}，请稍后重试。") from error
    if isinstance(error, httpx.RequestError):
        raise RuntimeError("无法连接花花日记后端，请检查网络和 API 地址。") from error
    raise error


def _decode_json(response: httpx.Response) -> dict | list:
    try:
        return response.json()
    except ValueError:
        raise RuntimeError("服务器返回了无法解析的响应，请稍后重试。") from None


async def get(path: str, params: dict = None) -> dict:
    request_headers, generation = request_context()
    try:
        response = await get_client().get(url(path), params=params, headers=request_headers)
        assert_session_generation(generation)
        _raise_auth_error(response)
        response.raise_for_status()
    except ValueError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError) as error:
        _translate_transport_error(error)
    return _decode_json(response)


async def get_optional(path: str, params: dict = None) -> Optional[dict]:
    request_headers, generation = request_context()
    try:
        response = await get_client().get(url(path), params=params, headers=request_headers)
        assert_session_generation(generation)
        _raise_auth_error(response)
        if response.status_code == 404:
            return None
        response.raise_for_status()
    except ValueError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError) as error:
        _translate_transport_error(error)
    return _decode_json(response)


async def post(path: str, body: dict = None, params: dict = None) -> dict:
    request_headers, generation = request_context()
    try:
        response = await get_client().post(url(path), params=params, json=body or {}, headers=request_headers)
        assert_session_generation(generation)
        _raise_auth_error(response)
        response.raise_for_status()
    except ValueError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError) as error:
        _translate_transport_error(error)
    return _decode_json(response)


async def post_files(
    path: str,
    files: list[tuple[str, bytes, str]],
    form_data: Optional[dict] = None,
) -> dict | list:
    request_headers, generation = request_context()
    try:
        multipart = [("files", (filename, content, mime)) for filename, content, mime in files]
        response = await get_client().post(
            url(path),
            files=multipart,
            data=form_data or None,
            headers=request_headers,
            timeout=httpx.Timeout(120, connect=30),
        )
        assert_session_generation(generation)
        _raise_auth_error(response)
        response.raise_for_status()
    except ValueError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError) as error:
        _translate_transport_error(error)
    return _decode_json(response)


async def put(path: str, body: dict = None) -> dict:
    request_headers, generation = request_context()
    try:
        response = await get_client().put(url(path), json=body or {}, headers=request_headers)
        assert_session_generation(generation)
        _raise_auth_error(response)
        response.raise_for_status()
    except ValueError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError) as error:
        _translate_transport_error(error)
    return _decode_json(response)


async def delete(path: str) -> dict:
    request_headers, generation = request_context()
    try:
        response = await get_client().delete(url(path), headers=request_headers)
        assert_session_generation(generation)
        _raise_auth_error(response)
        response.raise_for_status()
    except ValueError:
        raise
    except (httpx.RequestError, httpx.HTTPStatusError) as error:
        _translate_transport_error(error)
    return _decode_json(response)
