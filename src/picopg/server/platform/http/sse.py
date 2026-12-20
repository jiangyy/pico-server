"""Shared Server-Sent Events (SSE) stream pump and bounded backpressure queue."""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from typing import Generic, TypeVar

T = TypeVar("T")
logger = logging.getLogger("picopg.server")


class BoundedEventQueue(Generic[T]):
    """Bounded non-blocking queue that trips an overflow flag when a slow consumer falls behind."""

    def __init__(self, maxsize: int) -> None:
        self.events: queue.Queue[T] = queue.Queue(maxsize=maxsize)
        self.overflowed = threading.Event()

    def offer(self, item: T) -> None:
        try:
            self.events.put_nowait(item)
        except queue.Full:
            self.overflowed.set()


def pump_sse_stream(
    handler: BaseHTTPRequestHandler,
    events: queue.Queue[T],
    overflowed: threading.Event,
    *,
    heartbeat_seconds: float,
    render_event: Callable[[T], str | None],
    is_end: Callable[[T], bool] = lambda item: item is None,
    initial_comment: bytes = b": connected\n\n",
    initial_frames: Callable[[], list[str]] | None = None,
    overflow_warning: str = "event stream fell behind; closing it so the client resynchronizes",
) -> None:
    """Write an SSE response loop with heartbeats, backpressure cutoff, and clean socket teardown."""
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "keep-alive")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()
        if initial_comment:
            handler.wfile.write(initial_comment)
            handler.wfile.flush()
        if initial_frames is not None:
            for frame in initial_frames():
                handler.wfile.write(frame.encode("utf-8"))
            handler.wfile.flush()
        while not overflowed.is_set():
            try:
                item = events.get(timeout=heartbeat_seconds)
            except queue.Empty:
                handler.wfile.write(b": heartbeat\n\n")
                handler.wfile.flush()
                continue
            if is_end(item):
                break
            rendered = render_event(item)
            if rendered is None:
                continue
            handler.wfile.write(rendered.encode("utf-8"))
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionError, ConnectionResetError, OSError):
        pass
    finally:
        handler.close_connection = True
        if overflowed.is_set():
            logger.warning(overflow_warning)
