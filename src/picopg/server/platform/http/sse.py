"""Shared Server-Sent Events (SSE) stream pump and bounded backpressure queue."""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from typing import BinaryIO, Generic, Protocol, TypeVar

T = TypeVar("T")
logger = logging.getLogger("picopg.server")


class StreamWriter(Protocol):
    close_connection: bool
    wfile: BinaryIO

    def send_response(self, code: int, message: str | None = None) -> None: ...
    def send_header(self, keyword: str, value: str) -> None: ...
    def end_headers(self) -> None: ...


class BoundedEventQueue(Generic[T]):
    """一条 SSE 连接的待发通知。排满了就标记溢出：连接随即关掉，客户端重连时重新对齐，不会静默漏掉通知。"""

    def __init__(self, maxsize: int) -> None:
        self.events: queue.Queue[T] = queue.Queue(maxsize=maxsize)
        self.overflowed = threading.Event()

    def offer(self, item: T) -> None:
        try:
            self.events.put_nowait(item)
        except queue.Full:
            self.overflowed.set()


def pump_sse_stream(
    handler: StreamWriter,
    events: queue.Queue[T],
    overflowed: threading.Event,
    *,
    heartbeat_seconds: float,
    render_event: Callable[[T], str | None],
    overflow_warning: str,
) -> None:
    """Write events as they come, a comment when nothing does; render_event may skip one with None."""
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "keep-alive")
        # 反向代理攒着不发，另一头就一直看着旧的样子。
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()
        handler.wfile.write(b": connected\n\n")
        handler.wfile.flush()
        while not overflowed.is_set():
            try:
                event = events.get(timeout=heartbeat_seconds)
            except queue.Empty:
                # 断掉的连接在写的时候才发现：没有消息也要写点什么。
                handler.wfile.write(b": heartbeat\n\n")
                handler.wfile.flush()
                continue
            if event is None:
                break
            data = render_event(event)
            if data is None:
                continue
            handler.wfile.write(b"data: " + data.encode("utf-8") + b"\n\n")
            handler.wfile.flush()
    except OSError:
        pass
    finally:
        # 头里写了 keep-alive：不显式关掉，连接会留着等下一个请求，客户端就收不到流的结束。
        handler.close_connection = True
        if overflowed.is_set():
            logger.warning(overflow_warning)
