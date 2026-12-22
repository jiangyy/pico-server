"""Relaying live-lesson messages between a teacher and the students' seats, in memory.

The broker does not read the messages: they are bounded JSON objects passed on as they came.
Everything here lives in one process, so live lessons need a single picopg process.
"""

from __future__ import annotations

import json
import queue
import threading
from dataclasses import dataclass, field

#: 一条消息最多这么大：卡片、现场与学生的代码都远小于它。
MAX_MESSAGE_BYTES = 64 * 1024
#: 一路流最多积这么多条没送出：跟不上就关掉，让客户端重连后从老师整份重发的样子接上。
MAX_QUEUED = 256


class Shown:
    """信箱里的一个记号：全班看到的样子变了，去取最新的。取之前变了几次都只有一个。"""


SHOWN = Shown()


@dataclass(frozen=True, slots=True)
class Seat:
    """学生的一台设备：同一个学生两台设备各是一个座位，老师分别看到、分别发。"""

    principal_id: str
    replica_id: str

    def value(self) -> dict[str, str]:
        return {"principalId": self.principal_id, "replicaId": self.replica_id}


@dataclass(eq=False)
class Mailbox:
    run_id: str
    #: None 是老师的信箱：收全班的消息与在线变化。
    seat: Seat | None
    events: queue.Queue[str | Shown | None] = field(default_factory=lambda: queue.Queue(MAX_QUEUED))
    overflowed: threading.Event = field(default_factory=threading.Event)
    _told: threading.Event = field(default_factory=threading.Event)

    def shown(self) -> None:
        if not self._told.is_set():
            self._told.set()
            self.offer(SHOWN)

    def taking(self) -> None:
        """要去取了：在读之前放下记号，读的途中又变了就会再有一个。"""
        self._told.clear()

    def offer(self, event: str | Shown | None) -> None:
        try:
            self.events.put_nowait(event)
        except queue.Full:
            self.overflowed.set()


class MessageTooLarge(ValueError):
    pass


def encode(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise MessageTooLarge("message is too large")
    return text


class Broker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._boxes: list[Mailbox] = []

    def open(self, run_id: str, seat: Seat | None) -> Mailbox:
        box = Mailbox(run_id, seat)
        with self._lock:
            if seat is None:
                # 老师后连上（或刷新了页面）：先补上已经在线的座位。和挂上信箱是一步，中间进来的不会漏。
                for present in self._seats(run_id):
                    box.offer(encode({"presence": {**present.value(), "online": True}}))
            self._boxes.append(box)
        if seat is None:
            self.shown(run_id)
        else:
            self._to_teacher(run_id, {"presence": {**seat.value(), "online": True}})
        return box

    def close(self, box: Mailbox) -> None:
        with self._lock:
            if box not in self._boxes:
                return
            self._boxes.remove(box)
            still = box.seat is not None and any(
                other.run_id == box.run_id and other.seat == box.seat for other in self._boxes
            )
        if box.seat is not None and not still:
            self._to_teacher(box.run_id, {"presence": {**box.seat.value(), "online": False}})
        if box.seat is None:
            self.shown(box.run_id)

    def teacher_online(self, run_id: str) -> bool:
        return any(box.seat is None for box in self._of(run_id))

    def shown(self, run_id: str) -> None:
        """这节课给全班看的样子变了，或者老师来了、走了。"""
        for box in self._of(run_id):
            if box.seat is not None:
                box.shown()

    def hands_changed(self, run_id: str, seat: Seat) -> None:
        """举手或处理了：老师和举手的那台设备都要知道。"""
        for box in self._of(run_id):
            if box.seat is None or box.seat == seat:
                box.shown()

    def seats(self, run_id: str) -> tuple[Seat, ...]:
        with self._lock:
            return self._seats(run_id)

    def _seats(self, run_id: str) -> tuple[Seat, ...]:
        found = {box.seat for box in self._boxes if box.run_id == run_id and box.seat is not None}
        return tuple(sorted(found, key=lambda seat: (seat.principal_id, seat.replica_id)))

    def from_teacher(self, run_id: str, seat: Seat, message: object) -> bool:
        """送到这个座位；它不在线就送不到，返回 False，老师的心跳会在它回来后整份重发。"""
        event = encode({"message": message})
        delivered = False
        for box in self._of(run_id):
            if box.seat == seat:
                box.offer(event)
                delivered = True
        return delivered

    def from_student(self, run_id: str, seat: Seat, message: object) -> None:
        self._to_teacher(run_id, {"from": seat.value(), "message": message})

    def end(self, run_id: str) -> None:
        """下课：每一路流都收到结束，学生那边由租约撤掉现场。"""
        for box in self._of(run_id):
            box.offer(encode({"ended": True}))
            box.offer(None)

    def _to_teacher(self, run_id: str, value: object) -> None:
        event = encode(value)
        for box in self._of(run_id):
            if box.seat is None:
                box.offer(event)

    def _of(self, run_id: str) -> list[Mailbox]:
        with self._lock:
            return [box for box in self._boxes if box.run_id == run_id]
