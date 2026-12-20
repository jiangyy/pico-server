"""Declarative stdlib URL router with path template extraction, 405 detection, and error mapping."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import unquote

from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.errors import HttpError

RouteHandler = Callable[[HttpExchange, Mapping[str, str]], None]
#: 状态码与错误码；写出第三项时用它代替异常自己的话（原话会泄露内部细节时）。
ErrorRule = tuple[int, str] | tuple[int, str, str]
ErrorMap = Mapping[type[Exception], ErrorRule]


@dataclass(frozen=True, slots=True)
class _Pattern:
    segments: tuple[str, ...]

    @classmethod
    def compile(cls, template: str) -> _Pattern:
        if not template.startswith("/"):
            raise ValueError(f"route template must start with '/': {template!r}")
        return cls(tuple(template.split("/")[1:]) if template != "/" else ("",))

    def match(self, path: str) -> dict[str, str] | None:
        given = tuple(path.split("/")[1:]) if path != "/" else ("",)
        if len(given) != len(self.segments):
            return None
        params: dict[str, str] = {}
        for expected, raw in zip(self.segments, given, strict=True):
            if expected.startswith("{") and expected.endswith("}"):
                if not raw:
                    return None
                decoded = unquote(raw)
                if not decoded:
                    return None
                params[expected[1:-1]] = decoded
            elif expected != raw:
                return None
        return params

    @property
    def literals(self) -> int:
        return sum(not segment.startswith("{") for segment in self.segments)


@dataclass(slots=True)
class _RouteEntry:
    pattern: _Pattern
    methods: dict[str, RouteHandler] = field(default_factory=dict)


class Router:
    """Zero-dependency declarative router for one API boundary.

    一张路由表只有一份错误契约：功能在这里映射自己领域的错误码，那是给客户端的契约；没映射的错误往外抛，由 HTTP 入口统一处理。
    """

    def __init__(
        self,
        *,
        error_map: ErrorMap | None = None,
        before: Callable[[HttpExchange], None] | None = None,
    ) -> None:
        self._entries: list[_RouteEntry] = []
        self._error_map: ErrorMap = dict(error_map or {})
        self._before = before

    def add(self, method: str, template: str, handler: RouteHandler) -> None:
        pattern = _Pattern.compile(template)
        entry = next((item for item in self._entries if item.pattern == pattern), None)
        if entry is None:
            entry = _RouteEntry(pattern)
            self._entries.append(entry)
            # 写死的段越多越先匹配：lessons/published/{id} 排在 lessons/{run}/design 这类模板前面，与注册顺序无关。
            self._entries.sort(key=lambda item: item.pattern.literals, reverse=True)
        entry.methods[method.upper()] = handler

    def get(self, template: str, handler: RouteHandler) -> None:
        self.add("GET", template, handler)

    def head(self, template: str, handler: RouteHandler) -> None:
        self.add("HEAD", template, handler)

    def post(self, template: str, handler: RouteHandler) -> None:
        self.add("POST", template, handler)

    def delete(self, template: str, handler: RouteHandler) -> None:
        self.add("DELETE", template, handler)

    def dispatch(self, exchange: HttpExchange) -> bool:
        """Serve the request if a template matches its path; False leaves it to the next router."""
        found = self._match(exchange.path)
        if found is None:
            return False
        methods, params = found
        try:
            if self._before is not None:
                self._before(exchange)
            handler = methods.get(exchange.method.upper())
            if handler is None:
                raise HttpError(405, "method.not_allowed", "method not allowed")
            handler(exchange, params)
        except HttpError as error:
            exchange.error(error.status, error.code, error.message)
        except Exception as error:
            rule = self._rule_for(error)
            if rule is None:
                raise
            exchange.error(rule[0], rule[1], rule[2] if len(rule) == 3 else str(error))
        return True

    def _match(self, path: str) -> tuple[dict[str, RouteHandler], dict[str, str]] | None:
        for entry in self._entries:
            params = entry.pattern.match(path)
            if params is not None:
                return entry.methods, params
        return None

    def _rule_for(self, error: Exception) -> ErrorRule | None:
        """最具体的那个类说了算，映射表里谁先谁后都一样。"""
        return next(
            (self._error_map[cls] for cls in type(error).__mro__ if cls in self._error_map), None
        )
