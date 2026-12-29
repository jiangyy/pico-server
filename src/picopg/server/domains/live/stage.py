"""What a class is being shown right now: the latest value of each part, in memory.

The teacher's page writes parts whole, so a duplicate changes nothing, and a seat that joins or comes back
gets the latest values instead of the steps that led to them.

What an object shows is never read here. All this module knows about the parts:

- "place" is ``{"slide": id}``, "gaps" lists what was too large to send, and a name that starts with ``id/``
  belongs to that page. What comes after the page's name is the clients' own business
- "exploration" maps each experiment to its grant. ``devices`` in a grant holds what single devices are told
  instead, under ``[principalId, replicaId]`` written as JSON; a seat only ever sees what applies to it
- "showcase" is ``{"author", "view"}``, and the view holds one page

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

from picopg.server.domains.live.broker import Seat
from picopg.server.domains.live.reports import Hand, Report, observations
from picopg.server.domains.live.runs import LessonError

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


def _slide_of(place: object) -> str | None:
    slide = place.get("slide") if isinstance(place, dict) else None
    return slide if isinstance(slide, str) and slide else None


def of_page(key: str, slide: str) -> bool:
    """这一片是不是这一页公开画面的一部分：授权、展示和别的页都不是。"""
    return key in ("place", "gaps") or key.startswith(slide + "/")


def check_showcase(value: object) -> None:
    """给全班看的成果只能是一页的公开画面：别的页、授权和提示都不许夹在里面。"""
    if (
        not isinstance(value, dict)
        or set(value) != {"author", "view"}
        or not isinstance(value["author"], str)
        or not value["author"]
    ):
        raise LessonError("a showcase has an author and a view")
    view = value["view"]
    slide = _slide_of(view.get("place")) if isinstance(view, dict) else None
    if slide is None or set(view["place"]) != {"slide"} or any(not of_page(key, slide) for key in view):
        raise LessonError("a showcase carries only the public parts of one page")


@dataclass(frozen=True, slots=True)
class Grant:
    """一个实验的授权：对全班说的，和单独对某几台设备说的。"""

    everyone: dict[str, object]
    devices: dict[Seat, dict[str, object]]

    @classmethod
    def read(cls, value: Mapping[str, object]) -> Grant:
        devices = value.get("devices") or {}
        if not isinstance(devices, dict) or not all(isinstance(told, dict) for told in devices.values()):
            raise LessonError("invalid device instructions")
        return cls(
            {name: item for name, item in value.items() if name != "devices"},
            {_device(key): told for key, told in devices.items()},
        )

    def of(self, seat: Seat) -> dict[str, object]:
        return self.everyone | self.devices.get(seat, {})


def _device(key: str) -> Seat:
    """按内容认设备，不按写法：两边的 JSON 编码器不必逐字节一样。"""
    try:
        principal, replica = json.loads(key)
    except (ValueError, TypeError) as error:
        raise LessonError("a device is [principalId, replicaId]") from error
    if not isinstance(principal, str) or not isinstance(replica, str):
        raise LessonError("a device is [principalId, replicaId]")
    return Seat(principal, replica)


def read_grants(value: object) -> dict[str, Grant]:
    if not isinstance(value, dict):
        return {}
    return {key: Grant.read(grant) for key, grant in value.items() if isinstance(grant, dict)}


def for_seat(grants: Mapping[str, Grant], seat: Seat) -> dict[str, dict]:
    """Keep individual instructions on the podium and project only this seat's grant."""
    return {name: grant.of(seat) for name, grant in grants.items()}


@dataclass(slots=True)
class _Stage:
    """讲台画面状态机：负责接手抢占、递增序号校验、版本戳与按座位增量投影。"""

    epoch: str = field(default_factory=lambda: secrets.token_hex(4))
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
    grants: dict[str, Grant] = field(default_factory=dict)

    def claim(self) -> str:
        self.presenter, self.seq = secrets.token_hex(12), 0
        return self.presenter

    def check(self, presenter: str) -> None:
        if self.presenter is None:
            raise Unclaimed("nobody is presenting this lesson")
        if not secrets.compare_digest(self.presenter.encode(), presenter.encode()):
            raise NotPresenting("another page is presenting this lesson")

    def mark(self, version: int) -> str:
        return f"{self.epoch}.{version}"

    def at(self, mark: object) -> int | None:
        """这个记号说的是第几版；不是这里发出去的为 None。"""
        epoch, _, number = mark.partition(".") if isinstance(mark, str) else ("", "", "")
        return int(number) if epoch == self.epoch and number.isdecimal() and int(number) <= self.version else None

    def watching(self) -> str | None:
        """学生此刻该看着哪一页。"""
        return self.showing or self.slide

    def write(
        self,
        presenter: str,
        seq: int,
        parts: Mapping[str, object],
        encoded: Mapping[str, str],
    ) -> dict[str, str]:
        """校验讲台凭证与序号，写入真正变化的分片并返回变更集（无变化返回空字典）。"""
        self.check(presenter)
        if seq <= self.seq:
            return {}
        changed = {key: text for key, text in encoded.items() if self.parts.get(key, (0, "null"))[1] != text}
        merged = {key: text for key, (_, text) in self.parts.items()} | changed
        if sum(len(text.encode()) for text in merged.values()) > MAX_VIEW_BYTES:
            raise ViewTooLarge("the lesson shows more than the server keeps")
        grants = read_grants(parts["exploration"]) if "exploration" in changed else self.grants
        self.seq = seq
        if not changed:
            return {}
        self.version += 1
        for key, text in changed.items():
            self.parts[key] = (self.version, text)
        if "place" in changed:
            self.slide = _slide_of(parts["place"])
        if "showcase" in changed:
            showcase = parts["showcase"]
            self.showing = _slide_of(showcase["view"]["place"]) if isinstance(showcase, dict) else None
        self.grants = grants
        return changed

    def since(self, version: int, seat: Seat | None = None) -> tuple[int, str]:
        """这一版以后变了的片，拼成一个 JSON 对象；从 0 起就是整份。"""
        def project(key: str, text: str) -> str:
            if seat is None or key != "exploration" or text == "null":
                return text
            return json.dumps(for_seat(self.grants, seat), ensure_ascii=False, separators=(",", ":"))

        changed = (
            f"{json.dumps(key, ensure_ascii=False)}:{project(key, text)}"
            for key, (at, text) in self.parts.items()
            if at > version and not (version == 0 and text == "null")
        )
        return self.version, "{" + ",".join(changed) + "}"

    def teacher_snapshot(self, known: object) -> tuple[str, dict[str, object]]:
        """返回当前版本戳，以及当老师端版本落后时的公开画面快照。"""
        mark = self.mark(self.version)
        if known == mark:
            return mark, {}
        parts = {
            key: json.loads(text)
            for key, (_, text) in self.parts.items()
            if key != "exploration" and text != "null"
        }
        return mark, parts

    def behind_keys(self, seen: int, slide: str) -> list[str]:
        return [
            key
            for key, (at, _) in self.parts.items()
            if at > seen and (key == "showcase" or of_page(key, slide))
        ]


@dataclass(slots=True)
class _Collection:
    """一次正在进行的成果收集会话：绑定目标页与收集期间的画面演变轨迹。"""

    slide: str
    trail: dict[str, list[tuple[int, str]]]

    @classmethod
    def start(cls, slide: str, current_parts: Mapping[str, tuple[int, str]]) -> _Collection:
        return cls(slide=slide, trail={key: [entry] for key, entry in current_parts.items()})

    def record(self, version: int, changed: Mapping[str, str]) -> None:
        for key, text in changed.items():
            self.trail.setdefault(key, []).append((version, text))

    def pinned_for_page(self) -> dict[str, list[tuple[int, str]]]:
        return {key: history for key, history in self.trail.items() if of_page(key, self.slide)}

    def background_for(self, report: Report) -> dict[str, object] | None:
        """提取该设备上报版本对应的教师画面背景；若设备仍停在收集开始前的旧版则返回 None。"""
        if self.slide != report.status["slide"]:
            return None
        if any(history[0][0] > report.at for history in report.pinned.values()):
            return None
        background: dict[str, object] = {}
        for key, history in self.trail.items():
            seen = [text for at, text in history if at <= report.at]
            if seen and seen[-1] != "null" and of_page(key, self.slide):
                background[key] = json.loads(seen[-1])
        return background


@dataclass(slots=True)
class _LessonState:
    """单节课的内存实时总态：讲台画面 + 座位上报 + 举手 + 可选收集会话。"""

    stage: _Stage = field(default_factory=_Stage)
    reports: dict[Seat, Report] = field(default_factory=dict)
    #: 举手是一件单独的事：设备还没有一份报告、画面没跟上时也算数。
    hands: dict[Seat, Hand] = field(default_factory=dict)
    collection: _Collection | None = None


class LessonViews:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._lessons: dict[str, _LessonState] = {}

    # --- 1. 讲台画面（Stage） ---

    def claim(self, run_id: str) -> str:
        """换这个页面来讲：之前那个页面再写就是 NotPresenting。"""
        with self._lock:
            return self._lessons.setdefault(run_id, _LessonState()).stage.claim()

    def check_presenter(self, run_id: str, presenter: str) -> None:
        with self._lock:
            self._lessons.get(run_id, _LessonState()).stage.check(presenter)

    def write(self, run_id: str, presenter: str, seq: int, parts: Mapping[str, object]) -> bool:
        """seq 不比上次大的是迟到或重复的一份，不再写；返回有没有变。"""
        if parts.get("showcase") is not None:
            check_showcase(parts["showcase"])
        encoded = {
            key: json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            for key, value in parts.items()
        }
        with self._lock:
            state = self._lessons.get(run_id)
            if state is None:
                raise Unclaimed("nobody is presenting this lesson")
            changed = state.stage.write(presenter, seq, parts, encoded)
            if not changed:
                return False
            if state.collection is not None:
                state.collection.record(state.stage.version, changed)
            self._changed.notify_all()
            return True

    def since(self, run_id: str, version: int, seat: Seat | None = None) -> tuple[int, str]:
        with self._lock:
            state = self._lessons.get(run_id)
            if state is None:
                return 0, "{}"
            return state.stage.since(version, seat)

    def mark(self, run_id: str, version: int) -> str:
        with self._lock:
            return self._lessons.get(run_id, _LessonState()).stage.mark(version)

    # --- 2. 学生连接、上报与巡堂观察（Participation & Observation） ---

    def connect(self, run_id: str, seat: Seat) -> str:
        with self._lock:
            state = self._lessons.setdefault(run_id, _LessonState())
            return state.reports.setdefault(seat, Report()).connect()

    def disconnect(self, run_id: str, seat: Seat, token: str) -> None:
        with self._lock:
            state = self._lessons.get(run_id)
            if state and (report := state.reports.get(seat)) and report.connection == token:
                report.connection = None

    def report(self, run_id: str, seat: Seat, body: dict) -> dict:
        with self._changed:
            state = self._lessons.get(run_id)
            report = state.reports.get(seat) if state else None
            if not state or not report or not report.connection or body.get("connection") != report.connection:
                raise StaleConnection("inactive student connection")
            stage = state.stage
            at, slide = stage.at(body.get("version")), stage.watching()
            if slide is None or at is None or body.get("slide") != slide:
                raise LessonError("outdated teacher view")
            # 展示成果时各自的实验都收着，谁也不该报出一份来。
            grants = {} if stage.showing else for_seat(stage.grants, seat)
            updated = report.update(body, at, grants, slide)
            if updated and report.request and body.get("capture") == report.request and body.get("whole"):
                self._capture(state, seat, report)
            return {
                "seq": report.seq,
                "capture": report.request,
                "detail": time.monotonic() <= report.requested_until,
                "limited": report.status.get("limited", False),
            }

    def _capture(self, state: _LessonState, seat: Seat, report: Report) -> None:
        """收下这一份，连同它那一版的教师画面；那一版已经说不清了就再等它下一份。"""
        if state.collection is None:
            return
        background = state.collection.background_for(report)
        if background is None:
            return
        report.captured = {
            **report.status,
            "seat": seat.value(),
            "seq": report.seq,
            "version": state.stage.mark(report.at),
            "received": report.received,
            "scopes": report.scopes,
            "background": background,
        }
        report.request = None
        self._changed.notify_all()

    def observe(self, run_id: str, online: tuple[Seat, ...], offset: int, known: object) -> dict:
        with self._lock:
            state = self._lessons.get(run_id, _LessonState())
            mark, teacher_parts = state.stage.teacher_snapshot(known)
            rows = observations(state.reports, state.hands, online, offset)
            for row in rows:
                if "scopes" in row:
                    row["behind"] = state.stage.behind_keys(row["at"], row["slide"])
                if "at" in row:
                    row["version"] = state.stage.mark(row.pop("at"))
        return {"version": mark, "seats": rows, "teacher": teacher_parts}

    # --- 3. 举手与消手（Hands） ---

    def raise_hand(self, run_id: str, seat: Seat, hand: str) -> dict:
        """同一次举手送几遍都只算一次；已经处理过的不会因为迟到的一遍又举起来。"""
        if not 1 <= len(hand) <= 64:
            raise LessonError("invalid hand")
        with self._lock:
            hand_state = self._lessons.setdefault(run_id, _LessonState()).hands.setdefault(seat, Hand())
            hand_state.up(hand)
            return hand_state.value()

    def hand(self, run_id: str, seat: Seat) -> dict:
        with self._lock:
            state = self._lessons.get(run_id)
            return (state.hands.get(seat, Hand()) if state else Hand()).value()

    def hands(self, run_id: str) -> int:
        with self._lock:
            state = self._lessons.get(run_id)
            return sum(hand.raised is not None for hand in state.hands.values()) if state else 0

    def resolve(self, run_id: str, seat: Seat, hand: str) -> None:
        with self._lock:
            state = self._lessons.get(run_id)
            hand_state = state.hands.get(seat) if state else None
            if hand_state and hand_state.raised == hand:
                hand_state.raised = None

    # --- 4. 成果收集与下课清理（Collection & Lifecycle） ---

    def collect(self, run_id: str, roster: list[str], target: Seat | None, slide: str) -> dict:
        """Pin the first complete post-request reply per device, including seats outside the grid.

        What binds a collection is the page and each device's experiment, not the teacher's picture: the teacher may
        go on demonstrating. Turning the page stops waiting and keeps what has already come in.
        """
        with self._changed:
            state = self._lessons.get(run_id)
            if not state or state.stage.slide != slide:
                raise LessonError("the class is on another page")
            if state.stage.showing:
                raise LessonError("showcase in progress")
            if state.collection is not None:
                raise LessonError("collection in progress")
            selected = {
                seat: report
                for seat, report in state.reports.items()
                if seat.principal_id in roster and (target is None or seat == target)
            }
            if target and target not in selected:
                raise LessonError("unknown seat")
            missing = [
                {"principalId": name, "reason": "absent"}
                for name in roster
                if not target and not any(seat.principal_id == name for seat in selected)
            ]
            collection = _Collection.start(slide, state.stage.parts)
            state.collection = collection
            pinned = collection.pinned_for_page()
            pending = []
            for seat, report in selected.items():
                if not report.connection:
                    missing.append({**seat.value(), "reason": "offline"})
                    continue
                report.request, report.captured, report.pinned = secrets.token_hex(12), None, pinned
                report.requested_until = time.monotonic() + 9
                experiments = {key: grant.get("id") for key, grant in for_seat(state.stage.grants, seat).items()}
                pending.append((seat, report, experiments))

            def moved() -> bool:
                return state.stage.slide != slide or state.stage.showing is not None

            try:
                self._changed.wait_for(
                    lambda: (
                        all(not report.request for _, report, _ in pending)
                        or self._lessons.get(run_id) is not state
                        or moved()
                    ),
                    timeout=8,
                )
                if self._lessons.get(run_id) is not state:
                    raise LessonError("the class is over")
                results = _evaluate_collected(pending, moved(), missing)
            finally:
                state.collection = None
                for _, report, _ in pending:
                    report.request = report.captured = None
                    report.pinned = {}
        return {"slide": slide, "results": results, "missing": missing}

    def drop(self, run_id: str) -> None:
        with self._lock:
            self._lessons.pop(run_id, None)
            self._changed.notify_all()


def _evaluate_collected(
    pending: list[tuple[Seat, Report, dict[str, object]]],
    page_moved: bool,
    missing: list[dict[str, object]],
) -> list[dict]:
    results = []
    for seat, report, experiments in pending:
        item = report.captured
        if not item:
            reason = "moved" if page_moved else "timeout"
        elif item["limited"]:
            reason = "limited"
        elif any(state["id"] != experiments.get(key) for key, state in item["states"].items()):
            reason = "reset"
        elif not item["scopes"] or any(
            state["phase"] != "watch" and key not in item["scopes"]
            for key, state in item["states"].items()
        ):
            reason = "unavailable"
        else:
            results.append(item)
            continue
        missing.append({**seat.value(), "reason": reason})
    return results
