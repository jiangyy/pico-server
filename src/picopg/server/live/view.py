"""What a class is being shown right now: the latest value of each part, in memory.

The server does not read the parts. The teacher's page writes them whole, so a duplicate changes nothing,
and a seat that joins or comes back gets the latest values instead of the steps that led to them.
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
                for field_name in ("id", "mode", "revision"):
                    if field_name in override:
                        grant[field_name] = override[field_name]
    return json.dumps(grants, ensure_ascii=False, separators=(",", ":"))


class LessonViews:
    def __init__(self) -> None:
        self._lock = threading.Lock()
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
            report.update(body, view.version, grants, place["slide"])
            return {"seq": report.seq, "detail": time.monotonic() <= report.requested_until,
                    "limited": report.status.get("limited", False)}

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
