"""Structured HTTP API error: what a route raises instead of writing the response itself."""

from __future__ import annotations


class HttpError(Exception):
    """Explicit HTTP error carrying status code, machine-readable error code, and message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
