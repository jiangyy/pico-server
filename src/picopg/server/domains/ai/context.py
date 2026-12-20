"""Scoped AI execution context: guarantees principal, background tier, and client-disconnect state always reset."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

#: 这次请求是谁在用模型：HTTP 层认出身份后设上，模型的每一次调用都按它记账。
current_principal: ContextVar[str | None] = ContextVar("picopg_ai_principal", default=None)
#: 这次调用是助教在后台算（学生没提问）：留出一部分每小时额度给学生主动提问与老师起草批注。
current_background: ContextVar[bool] = ContextVar("picopg_ai_background", default=False)
#: 这次请求的客户端走了没有：HTTP 层设上。没设时（离线评测）当作一直在。
client_gone: ContextVar[Callable[[], bool] | None] = ContextVar(
    "picopg_ai_client_gone", default=None
)


@dataclass(frozen=True, slots=True)
class AiCallContext:
    principal_id: str | None = None
    background: bool = False
    is_client_gone: Callable[[], bool] | None = None


@contextmanager
def bind_ai_context(context: AiCallContext) -> Iterator[AiCallContext]:
    """Bind an AI execution context for the duration of a request and strictly reset on exit."""
    principal_token = current_principal.set(context.principal_id)
    background_token = current_background.set(context.background)
    gone_token = client_gone.set(context.is_client_gone)
    try:
        yield context
    finally:
        client_gone.reset(gone_token)
        current_background.reset(background_token)
        current_principal.reset(principal_token)


def is_current_client_gone() -> bool:
    check = client_gone.get()
    return check is not None and check()
