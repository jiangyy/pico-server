"""Latest per-device public lesson fragments. Access is serialized by LessonViews."""

import json
import secrets
import time
from collections import deque
from dataclasses import dataclass, field

from picopg.server.domains.live.broker import Seat
from picopg.server.domains.live.runs import LessonError

LIMIT = 1024 * 1024


@dataclass
class Hand:
    """一台设备的举手。heard 记着最近听过的几次：学生认得出哪次被处理了，迟到的旧一次也不会再举起来。"""

    raised: str | None = None
    heard: deque[str] = field(default_factory=lambda: deque(maxlen=16))

    def up(self, hand: str) -> None:
        if hand not in self.heard:
            self.heard.append(hand)
            self.raised = hand

    def value(self) -> dict[str, str | None]:
        return {"raised": self.raised, "resolved": self.heard[-1] if self.heard and self.raised is None else None}


@dataclass
class Report:
    connection: str | None = None
    seq: int = 0
    requested_until: float = 0
    status: dict = field(default_factory=dict)
    scopes: dict = field(default_factory=dict)
    received: float = 0
    #: 报告时那台设备摆成的是教师画面的第几版。
    at: int = 0
    request: str | None = None
    captured: dict | None = None
    #: 开始收集时这一页各片的样子：比这更早的画面配不出背景。
    pinned: dict[str, list[tuple[int, str]]] = field(default_factory=dict)

    def connect(self) -> str:
        self.connection = secrets.token_hex(16)
        self.seq = 0
        return self.connection

    def update(self, body: dict, at: int, grants: dict, slide: str) -> bool:
        seq = body.get("seq")
        if type(seq) is not int or seq <= 0:
            raise LessonError("invalid report sequence")
        if seq <= self.seq:
            return False
        states = body.get("states")
        if not isinstance(states, dict) or len(json.dumps(states).encode()) > 65536:
            raise LessonError("invalid participation")
        if not self.seq and not body.get("whole"):
            raise LessonError("missing baseline")
        next_scopes = {}
        for key, state in states.items():
            grant = grants.get(key)
            if not isinstance(grant, dict) or not isinstance(state, dict) or not state.get("id") or state.get("id") != grant.get("id"):
                raise LessonError("unknown experiment")
            if state.get("phase") not in ("personal", "watch", "restoring", "failed", "paused"):
                raise LessonError("invalid participation phase")
            if state.get("revision") != grant.get("revision"):
                raise LessonError("outdated classroom instruction")
            if state["phase"] == "watch" and grant.get("mode") != "watch":
                raise LessonError("unexpected viewing source")
            if set(state) - {"id", "phase", "allowed", "revision"} or "allowed" not in state:
                raise LessonError("invalid scope fields")
            expected = grant.get("allowed") if state["phase"] == "personal" else []
            if state["allowed"] != expected:
                raise LessonError("invalid permissions")
            if state["phase"] in ("personal", "paused") and grant.get("mode") != ("open" if state["phase"] == "personal" else "paused"):
                raise LessonError("experiment is not open")
            previous = self.status.get("states", {}).get(key, {})
            if not body.get("whole") and previous == state and key in self.scopes:
                next_scopes[key] = self.scopes[key]
        changes = body.get("changes", {})
        if not isinstance(changes, dict):
            raise LessonError("invalid fragments")
        requested = time.monotonic() <= self.requested_until
        for key, patch in changes.items():
            if key not in states or not isinstance(patch, dict) or states[key]["phase"] not in ("personal", "paused"):
                raise LessonError("unexpected public view")
            if requested:
                next_scopes[key] = next_scopes.get(key, {}) | patch
        status = {"slide": slide, "states": states, "limited": body.get("limited") is True}
        if not requested:
            next_scopes.clear()
        if changes and len(json.dumps(next_scopes, ensure_ascii=False, allow_nan=False).encode()) > LIMIT:
            status["limited"] = True
            next_scopes.clear()
        self.status, self.scopes, self.at = status, next_scopes, at
        self.received = time.time()
        self.seq = seq
        return True


def observations(reports: dict[Seat, Report], hands: dict[Seat, Hand], online: tuple[Seat, ...], offset: int) -> list[dict]:
    seats = sorted(set(reports) | set(hands) | set(online), key=lambda seat: (seat.principal_id, seat.replica_id))
    rows = []
    for index, seat in enumerate(seats):
        report = reports.get(seat)
        row = {**seat.value(), "online": seat in online, "hand": hands[seat].raised if seat in hands else None}
        if report and report.status:
            row.update(report.status, at=report.at, received=report.received, connected=bool(report.connection and report.seq))
        if report and offset <= index < offset + 4:
            report.requested_until = time.monotonic() + 6
            if report.status:
                row["scopes"] = report.scopes
        rows.append(row)
    return rows
