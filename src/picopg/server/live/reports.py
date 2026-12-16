"""Latest per-device public lesson fragments. Access is serialized by LessonViews."""

import json
import secrets
import time
from dataclasses import dataclass, field

from picopg.server.live.broker import Seat
from picopg.server.live.runs import LessonError

LIMIT = 1024 * 1024


@dataclass
class Report:
    connection: str | None = None
    seq: int = 0
    requested_until: float = 0
    status: dict = field(default_factory=dict)
    scopes: dict = field(default_factory=dict)
    received: float = 0
    hand: str | None = None
    last_hand: str | None = None
    request: str | None = None
    captured: dict | None = None

    def connect(self) -> str:
        self.connection = secrets.token_hex(16)
        self.seq = 0
        return self.connection

    def update(self, body: dict, version: int, grants: dict, slide: str) -> bool:
        seq = body.get("seq")
        if type(seq) is not int or seq <= 0:
            raise LessonError("invalid report sequence")
        if seq <= self.seq:
            return False
        if body.get("version") != version or body.get("slide") != slide:
            raise LessonError("outdated teacher view")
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
        status = {"version": version, "slide": slide, "states": states, "limited": body.get("limited") is True}
        if not requested:
            next_scopes.clear()
        if changes and len(json.dumps(next_scopes, ensure_ascii=False, allow_nan=False).encode()) > LIMIT:
            status["limited"] = True
            next_scopes.clear()
        hand = body.get("raise")
        if hand is not None:
            if not isinstance(hand, str) or not 1 <= len(hand) <= 64:
                raise LessonError("invalid hand")
            if hand != self.last_hand:
                self.hand = self.last_hand = hand
        self.status, self.scopes = status, next_scopes
        self.received = time.time()
        self.seq = seq
        return True


def observations(reports: dict[Seat, Report], online: tuple[Seat, ...], offset: int) -> list[dict]:
    seats = sorted(set(reports) | set(online), key=lambda seat: (seat.principal_id, seat.replica_id))
    rows = []
    for index, seat in enumerate(seats):
        report = reports.get(seat)
        row = {**seat.value(), "online": seat in online}
        if report and report.status:
            row.update(report.status, hand=report.hand, received=report.received, connected=bool(report.connection and report.seq))
        if report and offset <= index < offset + 4:
            report.requested_until = time.monotonic() + 6
            row["scopes"] = report.scopes
        rows.append(row)
    return rows
