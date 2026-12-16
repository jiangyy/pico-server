"""What a class is being shown right now: the latest value of each part, in memory.

The teacher's page writes parts whole, so a duplicate changes nothing, and a seat that joins or comes back
gets the latest values instead of the steps that led to them. What an object shows is never read here; only
three parts of the host are: "place", "exploration" (cut down to each seat's own grant) and "showcase".

What identifies what:

- the lesson's content: ``versionId``, fixed for the whole class
- the teacher's picture: an opaque mark, ``epoch.number``. The epoch is new whenever the picture starts over
  (a restarted server), so a mark never means two pictures
- an instruction: the ``revision`` of a grant; an experiment: the ``id`` of a grant
- a device's stream: the ``connection`` token
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

from picopg.server.live.broker import Seat
from picopg.server.live.reports import Hand, Report, observations
from picopg.server.live.runs import LessonError

#: 一节课此刻全部公开状态加起来最多这么大。
MAX_VIEW_BYTES = 16 * 1024 * 1024


class NotPresenting(LessonError):
    """拿着旧凭证的页面：这节课已经由另一个页面在讲。"""


class Unclaimed(LessonError):
    """没有页面在讲，例如服务器重启过：重新接手再整份发来。"""


class ViewTooLarge(LessonError):
    pass


class StaleConnection(LessonError):
    """这台设备已经换了一路连接，旧的那一路不再算数。"""


@dataclass(slots=True)
class _View:
    epoch: str = field(default_factory=lambda: secrets.token_hex(4))
    reports: dict[Seat, Report] = field(default_factory=dict)
    #: 举手是一件单独的事：设备还没有一份报告、画面没跟上时也算数。
    hands: dict[Seat, Hand] = field(default_factory=dict)
    #: 正在收集哪一页的成果。
    collecting: str | None = None
    #: 从开始收集起每片变过的样子：每份成果配它那台设备当时看到的那一版。
    trail: dict[str, list[tuple[int, str]]] | None = None
    presenter: str | None = None
    seq: int = 0
    version: int = 0
    #: 每一片的版本和 JSON；写成 null 的就是收走了，留着它，跟着看的人才知道它没了。
    parts: dict[str, tuple[int, str]] = field(default_factory=dict)
    #: 老师讲到哪一页。
    slide: str | None = None
    #: 正在给全班看的成果是哪一页的；没在展示为 None。和老师停着的那页各是各的。
    showing: str | None = None
    #: 每个计算范围的授权，连同单独给某台设备的指令。
    grants: dict[str, dict] = field(default_factory=dict)

    def mark(self, version: int) -> str:
        return f"{self.epoch}.{version}"

    def at(self, mark: object) -> int | None:
        """这个记号说的是第几版；不是这里发出去的为 None。"""
        epoch, _, number = mark.partition(".") if isinstance(mark, str) else ("", "", "")
        return int(number) if epoch == self.epoch and number.isdecimal() and int(number) <= self.version else None

    def watching(self) -> str | None:
        """学生此刻该看着哪一页。"""
        return self.showing or self.slide

    def put(self, parts: Mapping[str, object], texts: Mapping[str, str]) -> None:
        """收下变了的几片。"""
        self.version += 1
        for key, text in texts.items():
            self.parts[key] = (self.version, text)
            if self.trail is not None:
                self.trail.setdefault(key, []).append((self.version, text))
        if "place" in texts:
            self.slide = _slide_of(parts["place"])
        if "showcase" in texts:
            showcase = parts["showcase"]
            self.showing = _slide_of(showcase["view"]["place"]) if isinstance(showcase, dict) else None
        if "exploration" in texts:
            grants = parts["exploration"]
            self.grants = {key: grant for key, grant in grants.items() if isinstance(grant, dict)} if isinstance(grants, dict) else {}


def _slide_of(place: object) -> str | None:
    slide = place.get("slide") if isinstance(place, dict) else None
    return slide if isinstance(slide, str) and slide else None


def of_page(key: str, slide: str) -> bool:
    """这一片是不是这一页公开画面的一部分：授权、展示和别的页都不是。"""
    return key in ("place", "gaps") or key.startswith(slide + "/")


def check_showcase(value: object) -> None:
    """给全班看的成果只能是一页的公开画面：别的页、授权和提示都不许夹在里面。"""
    if not isinstance(value, dict) or set(value) != {"author", "view"} or not isinstance(value["author"], str) or not value["author"]:
        raise LessonError("a showcase has an author and a view")
    view = value["view"]
    slide = _slide_of(view.get("place")) if isinstance(view, dict) else None
    if slide is None or set(view["place"]) != {"slide"} or any(not of_page(key, slide) for key in view):
        raise LessonError("a showcase carries only the public parts of one page")


def for_seat(grants: Mapping[str, dict], seat: Seat) -> dict[str, dict]:
    """Keep individual instructions on the podium and project only this seat's grant."""
    key = json.dumps([seat.principal_id, seat.replica_id], ensure_ascii=False, separators=(",", ":"))
    own = {}
    for name, grant in grants.items():
        devices = grant.get("devices")
        override = devices.get(key) if isinstance(devices, dict) else None
        own[name] = {field_name: value for field_name, value in grant.items() if field_name != "devices"}
        if isinstance(override, dict):
            own[name].update({field_name: override[field_name] for field_name in ("id", "mode", "revision", "hint") if field_name in override})
    return own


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
        if parts.get("showcase") is not None:
            check_showcase(parts["showcase"])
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
            view.put(parts, changed)
            self._changed.notify_all()
            return True

    def since(self, run_id: str, version: int, seat: Seat | None = None) -> tuple[int, str]:
        """这一版以后变了的片，拼成一个 JSON 对象；从 0 起就是整份。"""
        with self._lock:
            view = self._views.get(run_id)
            if view is None:
                return 0, "{}"
            def project(key: str, text: str) -> str:
                if seat is None or key != "exploration" or text == "null":
                    return text
                return json.dumps(for_seat(view.grants, seat), ensure_ascii=False, separators=(",", ":"))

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

    def mark(self, run_id: str, version: int) -> str:
        with self._lock:
            return self._views.setdefault(run_id, _View()).mark(version)

    def report(self, run_id: str, seat: Seat, body: dict) -> dict:
        with self._changed:
            view = self._views.get(run_id)
            report = view.reports.get(seat) if view else None
            if not view or not report or not report.connection or body.get("connection") != report.connection:
                raise StaleConnection("inactive student connection")
            at, slide = view.at(body.get("version")), view.watching()
            if slide is None or at is None or body.get("slide") != slide:
                raise LessonError("outdated teacher view")
            # 展示成果时各自的实验都收着，谁也不该报出一份来。
            grants = {} if view.showing else for_seat(view.grants, seat)
            if report.update(body, at, grants, slide) and report.request and body.get("capture") == report.request and body.get("whole"):
                self._capture(view, seat, report)
            return {"seq": report.seq, "capture": report.request,
                    "detail": time.monotonic() <= report.requested_until,
                    "limited": report.status.get("limited", False)}

    def _capture(self, view: _View, seat: Seat, report: Report) -> None:
        """收下这一份，连同它那一版的教师画面；那一版已经说不清了就再等它下一份。"""
        if view.trail is None or view.collecting != report.status["slide"] or any(history[0][0] > report.at for history in report.pinned.values()):
            return
        background = {}
        for key, history in view.trail.items():
            seen = [text for at, text in history if at <= report.at]
            if seen and seen[-1] != "null" and of_page(key, report.status["slide"]):
                background[key] = json.loads(seen[-1])
        report.captured = {**report.status, "seat": seat.value(), "seq": report.seq, "version": view.mark(report.at),
                           "received": report.received, "scopes": report.scopes, "background": background}
        report.request = None
        self._changed.notify_all()

    def raise_hand(self, run_id: str, seat: Seat, hand: str) -> dict:
        """同一次举手送几遍都只算一次；已经处理过的不会因为迟到的一遍又举起来。"""
        if not 1 <= len(hand) <= 64:
            raise LessonError("invalid hand")
        with self._lock:
            state = self._views.setdefault(run_id, _View()).hands.setdefault(seat, Hand())
            if hand != state.last:
                state.raised = state.last = hand
            return state.value()

    def hand(self, run_id: str, seat: Seat) -> dict:
        with self._lock:
            view = self._views.get(run_id)
            return (view.hands.get(seat, Hand()) if view else Hand()).value()

    def hands(self, run_id: str) -> int:
        with self._lock:
            view = self._views.get(run_id)
            return sum(hand.raised is not None for hand in view.hands.values()) if view else 0

    def resolve(self, run_id: str, seat: Seat, hand: str) -> None:
        with self._lock:
            view = self._views.get(run_id)
            state = view.hands.get(seat) if view else None
            if state and state.raised == hand:
                state.raised = None

    def collect(self, run_id: str, roster: list[str], target: Seat | None, slide: str) -> dict:
        """Pin the first complete post-request reply per device, including seats outside the grid.

        What binds a collection is the page and each device's experiment, not the teacher's picture: the teacher may
        go on demonstrating. Turning the page stops waiting and keeps what has already come in.
        """
        with self._changed:
            view = self._views.get(run_id)
            if not view or view.slide != slide:
                raise LessonError("the class is on another page")
            if view.showing:
                raise LessonError("showcase in progress")
            if view.trail is not None:
                raise LessonError("collection in progress")
            selected = {seat: report for seat, report in view.reports.items()
                        if seat.principal_id in roster and (target is None or seat == target)}
            if target and target not in selected:
                raise LessonError("unknown seat")
            missing = [{"principalId": name, "reason": "absent"} for name in roster
                       if not target and not any(seat.principal_id == name for seat in selected)]
            view.collecting = slide
            view.trail = {key: [entry] for key, entry in view.parts.items()}
            pinned = {key: history for key, history in view.trail.items() if of_page(key, slide)}
            pending = []
            for seat, report in selected.items():
                if not report.connection:
                    missing.append({**seat.value(), "reason": "offline"})
                    continue
                report.request, report.captured, report.pinned = secrets.token_hex(12), None, pinned
                report.requested_until = time.monotonic() + 9
                pending.append((seat, report, {key: grant.get("id") for key, grant in for_seat(view.grants, seat).items()}))

            def moved() -> bool:
                return view.slide != slide or view.showing is not None

            try:
                self._changed.wait_for(lambda: all(not report.request for _, report, _ in pending)
                                       or self._views.get(run_id) is not view or moved(), timeout=8)
                if self._views.get(run_id) is not view:
                    raise LessonError("the class is over")
                results = []
                for seat, report, experiments in pending:
                    item = report.captured
                    if not item:
                        reason = "moved" if moved() else "timeout"
                    elif item["limited"]:
                        reason = "limited"
                    elif any(state["id"] != experiments.get(key) for key, state in item["states"].items()):
                        reason = "reset"
                    elif not item["scopes"] or any(state["phase"] != "watch" and key not in item["scopes"]
                                                   for key, state in item["states"].items()):
                        reason = "unavailable"
                    else:
                        results.append(item)
                        continue
                    missing.append({**seat.value(), "reason": reason})
            finally:
                view.collecting = view.trail = None
                for _, report, _ in pending:
                    report.request = report.captured = None
                    report.pinned = {}
        return {"slide": slide, "results": results, "missing": missing}

    def observe(self, run_id: str, online: tuple[Seat, ...], offset: int, known: object) -> dict:
        with self._lock:
            view = self._views.get(run_id, _View())
            mark = view.mark(view.version)
            parts = {} if known == mark else {key: text for key, (_, text) in view.parts.items() if key != "exploration" and text != "null"}
            rows = observations(view.reports, view.hands, online, offset)
            for row in rows:
                if "scopes" in row:
                    seen = row["at"]
                    row["behind"] = [key for key, (at, _) in view.parts.items()
                                     if at > seen and (key == "showcase" or of_page(key, row["slide"]))]
                if "at" in row:
                    row["version"] = view.mark(row.pop("at"))
        return {"version": mark, "seats": rows, "teacher": {k: json.loads(v) for k, v in parts.items()}}

    def drop(self, run_id: str) -> None:
        with self._lock:
            self._views.pop(run_id, None)
            self._changed.notify_all()
