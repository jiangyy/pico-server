"""Unified authentication and role authorization guards (401 vs 403)."""

from __future__ import annotations

from collections.abc import Callable

from picopg.server.platform.http.context import HttpExchange, ReplicaIdentity
from picopg.server.platform.http.errors import HttpError


def require_authenticated(exchange: HttpExchange) -> ReplicaIdentity:
    """Require a valid user Session; raise 401 auth.required when unauthenticated."""
    identity = exchange.authenticated_replica()
    if identity is None:
        raise HttpError(401, "auth.required", "valid Session required")
    return identity


def require_teacher(
    exchange: HttpExchange,
    is_teacher: Callable[[str], bool],
) -> ReplicaIdentity:
    """Require an authenticated principal who teaches at least one class (401 vs 403)."""
    identity = require_authenticated(exchange)
    if not is_teacher(identity.principal_id):
        raise HttpError(403, "teacher.forbidden", "teacher role required")
    return identity


def require_operator(exchange: HttpExchange) -> None:
    """Require a valid operator token or operator session cookie; raise 401 when missing."""
    if not exchange.operator_authorized():
        raise HttpError(401, "auth.required", "valid operator token required")
