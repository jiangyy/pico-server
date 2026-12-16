"""What a class is being shown right now: the latest value of each part, in memory.

The teacher's page writes parts whole, so a duplicate changes nothing, and a seat that joins or comes back
gets the latest values instead of the steps that led to them. What an object shows is never read here; only
three parts of the host are: "place", "exploration" (cut down to each seat's own grant) and "showcase".
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

from picopg.server.live.broker import Seat
from picopg.server.live.reports import Report, observations
from picopg.server.live.runs import LessonError

#: 一节课此刻全部公开状态加起来最多这么大。
MAX_VIEW_BYTES = 16 * 1024 * 1024


class NotPresenting(LessonError):
    """拿着旧凭证的页面：这节课已经由另一个页面在讲。"""


class Unclaimed(LessonError):
    """没有页面在讲，例如服务器重启过：重新接手再整份发来。"""


class ViewTooLarge(LessonError):
    pass


@dataclass(slots=True)
class _View:
    reports: dict[Seat, Report] = field(default_factory=dict)
    presenter: str | None = None
    seq: int = 0
    version: int = 0
    #: 每一片的版本和 JSON；写成 null 的就是收走了，留着它，跟着看的人才知道它没了。
    parts: dict[str, tuple[int, str]] = field(default_factory=dict)


def for_seat(text: str, seat: Seat) -> str:
    """Keep individual instructions on the podium and project only this seat's grant."""
    if '"devices"' not in text:
        return text
    grants = json.loads(text)
    key = json.dumps([seat.principal_id, seat.replica_id], ensure_ascii=False, separators=(",", ":"))
    if isinstance(grants, dict):
        for grant in grants.values():
            if not isinstance(grant, dict):
                continue
            devices = grant.pop("devices", {})
            override = devices.get(key) if isinstance(devices, dict) else None
            if isinstance(override, dict):
                for field_name in ("id", "mode", "revision", "hint"):
                    if field_name in override:
                        grant[field_name] = override[field_name]
    return json.dumps(grants, ensure_ascii=False, separators=(",", ":"))


class LessonViews:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._views: dict[str, _View] = {}

    def claim(self, run_id: str) -> str:
        """换这个页面来讲：之前那个页面再写就是 NotPresenting。"""
        with self._lock:
            view = self._views.setdefault(run_id, _View())
            view.presenter, view.seq = secrets.token_hex(12), 0
            return view.presenter

    def write(self, run_id: str, presenter: str, seq: int, parts: Mapping[str, object]) -> bool:
        """seq 不比上次大的是迟到或重复的一份，不再写；返回有没有变。"""
        encoded = {key: json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) for key, value in parts.items()}
        with self._lock:
            view = self._views.get(run_id)
            if view is None or view.presenter is None:
                raise Unclaimed("nobody is presenting this lesson")
            if not secrets.compare_digest(view.presenter.encode(), presenter.encode()):
                raise NotPresenting("another page is presenting this lesson")
            if seq <= view.seq:
                return False
            changed = {key: text for key, text in encoded.items() if view.parts.get(key, (0, "null"))[1] != text}
            size = sum(len(text.encode()) for text in ({key: text for key, (_, text) in view.parts.items()} | changed).values())
            if size > MAX_VIEW_BYTES:
                raise ViewTooLarge("the lesson shows more than the server keeps")
            view.seq = seq
            if not changed:
                return False
            view.version += 1
            self._changed.notify_all()
            view.parts.update({key: (view.version, text) for key, text in changed.items()})
            return True

    def since(self, run_id: str, version: int, seat: Seat | None = None) -> tuple[int, str]:
        """这一版以后变了的片，拼成一个 JSON 对象；从 0 起就是整份。"""
        with self._lock:
            view = self._views.get(run_id)
            if view is None:
                return 0, "{}"
            def project(key: str, text: str) -> str:
                return for_seat(text, seat) if seat and key == "exploration" else text

            changed = (
                f"{json.dumps(key, ensure_ascii=False)}:{project(key, text)}"
                for key, (at, text) in view.parts.items() if at > version and not (version == 0 and text == "null")
            )
            return view.version, "{" + ",".join(changed) + "}"

    def connect(self, run_id: str, seat: Seat) -> str:
        with self._lock:
            view = self._views.setdefault(run_id, _View())
            return view.reports.setdefault(seat, Report()).connect()

    def disconnect(self, run_id: str, seat: Seat, token: str) -> None:
        with self._lock:
            view = self._views.get(run_id)
            if view and (report := view.reports.get(seat)) and report.connection == token:
                report.connection = None

    def report(self, run_id: str, seat: Seat, body: dict) -> dict:
        with self._lock:
            view = self._views.get(run_id)
            report = view.reports.get(seat) if view else None
            if not view or not report or not report.connection or body.get("connection") != report.connection:
                raise NotPresenting("inactive student connection")
            grants = json.loads(for_seat(view.parts.get("exploration", (0, "{}"))[1], seat)) or {}
            place = json.loads(view.parts.get("place", (0, "{}"))[1])
            if not isinstance(place, dict) or not isinstance(grants, dict) or not place.get("slide"):
                raise LessonError("lesson not ready")
            if view.parts.get("showcase", (0, "null"))[1] != "null":
                grants = {}
            updated = report.update(body, view.version, grants, place["slide"])
            if updated and report.request and body.get("capture") == report.request and body.get("whole"):
                report.captured = {**report.status, "seat": seat.value(), "seq": report.seq,
                                   "received": report.received, "scopes": report.scopes}
                report.request = None
                self._changed.notify_all()
            return {"seq": report.seq, "hand": report.hand, "capture": report.request,
                    "resolved": report.last_hand if report.hand is None else None,
                    "detail": time.monotonic() <= report.requested_until,
                    "limited": report.status.get("limited", False)}

    def hands(self, run_id: str) -> int:
        with self._lock:
            view = self._views.get(run_id)
            return sum(report.hand is not None for report in view.reports.values()) if view else 0

    def resolve(self, run_id: str, seat: Seat, hand: str) -> None:
        with self._lock:
            view = self._views.get(run_id)
            report = view.reports.get(seat) if view else None
            if report and report.hand == hand:
                report.hand = None

    def collect(self, run_id: str, roster: list[str], target: Seat | None, version: int) -> dict:
        """Pin the first complete post-request reply per device, including seats outside the grid."""
        with self._changed:
            view = self._views.get(run_id)
            if not view or view.version != version or "place" not in view.parts:
                raise LessonError("teacher view changed")
            if view.parts.get("showcase", (0, "null"))[1] != "null":
                raise LessonError("showcase in progress")
            if any(report.request or report.captured for report in view.reports.values()):
                raise LessonError("collection in progress")
            place = json.loads(view.parts["place"][1])
            if not isinstance(place, dict) or not isinstance(place.get("slide"), str):
                raise LessonError("missing slide")
            slide = place["slide"]
            teacher = {key: value for key, (_, value) in view.parts.items()
                       if key in ("place", "gaps") or key.startswith(slide + "/")}
            selected = {seat: report for seat, report in view.reports.items()
                        if seat.principal_id in roster and (target is None or seat == target)}
            if target and target not in selected:
                raise LessonError("unknown seat")
            missing = [{"principalId": name, "reason": "absent"} for name in roster
                       if not target and not any(seat.principal_id == name for seat in selected)]
            pending = []
            for seat, report in selected.items():
                if not report.connection:
                    missing.append({**seat.value(), "reason": "offline"})
                    continue
                report.request = secrets.token_hex(12)
                report.captured = None
                report.requested_until = time.monotonic() + 9
                pending.append((seat, report))
            try:
                self._changed.wait_for(lambda: all(not report.request for _, report in pending)
                                       or self._views.get(run_id) is not view or view.version != version, timeout=8)
                if self._views.get(run_id) is not view or view.version != version:
                    raise LessonError("teacher view changed")
                results = []
                for seat, report in pending:
                    item = report.captured
                    if not item:
                        reason = "timeout"
                    elif item["limited"]:
                        reason = "limited"
                    elif not item["scopes"] or any(state["phase"] != "watch" and key not in item["scopes"]
                                                   for key, state in item["states"].items()):
                        reason = "unavailable"
                    else:
                        results.append(item)
                        continue
                    missing.append({**seat.value(), "reason": reason})
            finally:
                for _, report in pending:
                    report.request = report.captured = None
        return {"version": version, "slide": slide, "results": results, "missing": missing,
                "teacher": {key: json.loads(value) for key, value in teacher.items()}}

    def observe(self, run_id: str, online: tuple[Seat, ...], offset: int, known: object) -> dict:
        with self._lock:
            view = self._views.get(run_id, _View())
            parts = {key: text for key, (_, text) in view.parts.items() if key != "exploration" and view.version != known}
            rows = observations(view.reports, online, offset)
            version = view.version
        return {"version": version, "seats": rows, "teacher": {k: json.loads(v) for k, v in parts.items()}}

    def drop(self, run_id: str) -> None:
        with self._lock:
            self._views.pop(run_id, None)
            self._changed.notify_all()
