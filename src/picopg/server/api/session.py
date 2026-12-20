"""Session authentication routes: student/teacher sign-in, device renewal, and operator sign-in."""

from __future__ import annotations

from collections.abc import Mapping

from picopg.server.domains.auth.limiter import LoginLimiter
from picopg.server.domains.auth.model import PrincipalAccount
from picopg.server.domains.auth.registry import BrowserSession, FileSessionRegistry
from picopg.server.platform.http.context import NO_STORE_HEADERS, HttpExchange
from picopg.server.platform.http.errors import HttpError
from picopg.server.platform.http.guards import require_authenticated
from picopg.server.platform.http.router import Router
from picopg.server.platform.validation import same_secret

SESSION_COOKIE = "picopg_session"
DEVICE_COOKIE = "picopg_device"
OPERATOR_SESSION_COOKIE = "picopg_operator_session"
DEVICE_SECONDS = 365 * 24 * 60 * 60


def build_session_router(
    *,
    session_registry: FileSessionRegistry | None,
    principal_accounts: tuple[PrincipalAccount, ...],
    login_limiter: LoginLimiter,
    replica_token: str,
    secure_cookies: bool,
) -> Router:
    router = Router(error_map={ValueError: (400, "session.invalid")})
    if session_registry is None:
        return router

    def set_cookie(name: str, value: str, max_age: int) -> tuple[str, str]:
        parts = [f"{name}={value}", "Path=/", f"Max-Age={max_age}", "HttpOnly", "SameSite=Strict"]
        if secure_cookies:
            parts.append("Secure")
        return "Set-Cookie", "; ".join(parts)

    def is_native(req: HttpExchange) -> bool:
        """Native clients (Electron) keep tokens in OS-encrypted storage instead of a cookie jar."""
        return req.headers.get("X-Pico-Client") == "native"

    def check_secret(req: HttpExchange, accepted: bool, what: str) -> None:
        if not accepted:
            login_limiter.failed(req.client_address)
            raise HttpError(401, "auth.required", f"valid {what} required")

    def refuse_when_limited(req: HttpExchange) -> None:
        if login_limiter.blocked(req.client_address):
            raise HttpError(429, "auth.limited", "too many failed sign-ins; try again later")

    def send_created(req: HttpExchange, session: BrowserSession) -> None:
        identity = {
            "principalId": session.identity.principal_id,
            "replicaId": session.identity.replica_id,
        }
        if is_native(req):
            tokens = {
                "sessionToken": session.session_token,
                "deviceToken": session.device_token,
                "expiresAt": session.expires_at,
            }
            req.send_no_store_json(201, {**identity, **tokens})
            return
        req.send_json(201, identity, (
            set_cookie(SESSION_COOKIE, session.session_token, session_registry.ttl_seconds),
            set_cookie(DEVICE_COOKIE, session.device_token, DEVICE_SECONDS),
            *NO_STORE_HEADERS,
        ))

    def get_session(req: HttpExchange, _params: Mapping[str, str]) -> None:
        identity = require_authenticated(req)
        req.send_no_store_json(
            200, {"principalId": identity.principal_id, "replicaId": identity.replica_id}
        )

    def create_session(req: HttpExchange, _params: Mapping[str, str]) -> None:
        native = is_native(req)
        body = req.read_json()
        allowed = {"accessCode", "deviceToken"} if native else {"accessCode"}
        if not isinstance(body, dict) or "accessCode" not in body or not set(body) <= allowed:
            raise ValueError("body must contain accessCode")
        access_code = body["accessCode"]
        if not isinstance(access_code, str) or not access_code:
            raise ValueError("accessCode must be non-empty")
        refuse_when_limited(req)
        account = next(
            (item for item in principal_accounts if same_secret(access_code, item.access_code)),
            None,
        )
        check_secret(req, account is not None, "access code")
        assert account is not None
        device = body.get("deviceToken") if native else req.cookie_token(DEVICE_COOKIE)
        if device is not None and (not isinstance(device, str) or not device):
            raise ValueError("deviceToken must be non-empty")
        send_created(req, session_registry.bootstrap(account.principal_id, device))

    def delete_session(req: HttpExchange, _params: Mapping[str, str]) -> None:
        token = req.bearer_token() or req.cookie_token(SESSION_COOKIE)
        if token is not None:
            session_registry.revoke(token)
        send_signed_out(req, SESSION_COOKIE)

    def send_signed_out(req: HttpExchange, cookie: str) -> None:
        req.send_json(200, {"status": "signedOut"}, (set_cookie(cookie, "", 0), *NO_STORE_HEADERS))

    def renew_device(req: HttpExchange, _params: Mapping[str, str]) -> None:
        """客户端发现本机存储是空的（浏览器清掉了站点数据）：换一台新设备再写，否则新写的记录接不上旧设备留在 Server 上的日志。"""
        token = req.bearer_token() if is_native(req) else req.cookie_token(SESSION_COOKIE)
        session = None if token is None else session_registry.renew_device(token)
        if session is None:
            raise HttpError(401, "auth.required", "valid Session required")
        send_created(req, session)

    def create_operator_session(req: HttpExchange, _params: Mapping[str, str]) -> None:
        body = req.read_json()
        if not isinstance(body, dict) or set(body) != {"token"}:
            raise ValueError("body must contain token")
        refuse_when_limited(req)
        check_secret(req, same_secret(body["token"], replica_token), "operator token")
        created = session_registry.create_operator()
        req.send_json(201, {"status": "authenticated"}, (
            set_cookie(OPERATOR_SESSION_COOKIE, created.token, session_registry.ttl_seconds),
            *NO_STORE_HEADERS,
        ))

    def delete_operator_session(req: HttpExchange, _params: Mapping[str, str]) -> None:
        token = req.cookie_token(OPERATOR_SESSION_COOKIE)
        if token is not None:
            session_registry.revoke_operator(token)
        send_signed_out(req, OPERATOR_SESSION_COOKIE)

    router.get("/api/v1/session", get_session)
    router.post("/api/v1/session", create_session)
    router.delete("/api/v1/session", delete_session)
    router.post("/api/v1/session/device", renew_device)
    router.post("/api/v1/operator/session", create_operator_session)
    router.delete("/api/v1/operator/session", delete_operator_session)
    return router
