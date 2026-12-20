"""Declarative stdlib URL router with path template extraction, 405 detection, and error mapping."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import unquote

from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.errors import HttpError

RouteHandler = Callable[[HttpExchange, Mapping[str, str]], None]
ErrorMapper = Callable[[Exception], tuple[int, str, str] | None]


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


@dataclass(slots=True)
class _RouteEntry:
    pattern: _Pattern
    methods: dict[str, RouteHandler] = field(default_factory=dict)


class Router:
    """Zero-dependency declarative router for one API boundary."""

    def __init__(
        self,
        *,
        error_map: Mapping[type[Exception], tuple[int, str]] | None = None,
        error_mapper: ErrorMapper | None = None,
        before: Callable[[HttpExchange], None] | None = None,
    ) -> None:
        self._entries: dict[str, _RouteEntry] = {}
        self._error_map: dict[type[Exception], tuple[int, str]] = dict(error_map or {})
        self._error_mapper = error_mapper
        self._before = before

    def add(self, method: str, template: str, handler: RouteHandler) -> None:
        entry = self._entries.get(template)
        if entry is None:
            entry = _RouteEntry(_Pattern.compile(template))
            self._entries[template] = entry
        entry.methods[method.upper()] = handler

    def get(self, template: str, handler: RouteHandler) -> None:
        self.add("GET", template, handler)

    def post(self, template: str, handler: RouteHandler) -> None:
        self.add("POST", template, handler)

    def put(self, template: str, handler: RouteHandler) -> None:
        self.add("PUT", template, handler)

    def delete(self, template: str, handler: RouteHandler) -> None:
        self.add("DELETE", template, handler)

    def dispatch(self, exchange: HttpExchange) -> bool:
        matched_methods: dict[str, RouteHandler] | None = None
        matched_params: dict[str, str] | None = None
        for entry in self._entries.values():
            params = entry.pattern.match(exchange.path)
            if params is not None:
                matched_methods = entry.methods
                matched_params = params
                break
        if matched_methods is None or matched_params is None:
            return False

        try:
            if self._before is not None:
                self._before(exchange)
            handler = matched_methods.get(exchange.method.upper())
            if handler is None:
                exchange.error(405, "method.not_allowed", "method not allowed")
                return True
            handler(exchange, matched_params)
        except HttpError as error:
            exchange.error(error.status, error.code, error.message)
        except Exception as error:
            mapped = self._resolve_error(error)
            if mapped is None:
                raise
            status, code, message = mapped
            exchange.error(status, code, message)
        return True

    def _resolve_error(self, error: Exception) -> tuple[int, str, str] | None:
        if self._error_mapper is not None:
            custom = self._error_mapper(error)
            if custom is not None:
                return custom
        for cls, (status, code) in self._error_map.items():
            if isinstance(error, cls):
                return status, code, str(error)
        return None
