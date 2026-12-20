"""Structured HTTP API errors and sent-response sentinel."""

from __future__ import annotations


class ResponseSent(Exception):
    """Raised when an HTTP handler has already written (or aborted) the response."""


class HttpError(Exception):
    """Explicit HTTP error carrying status code, machine-readable error code, and message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
