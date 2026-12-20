"""Lesson runs: when a teacher opened a live lesson for a class and when it ended, kept in the class's Log."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from picopg.replica import ReplicatedRecord
from picopg.server.platform.persistence.appender import AppendServer, append_locked
from picopg.server.platform.persistence.projector import LogCursorProjector
from picopg.server.platform.validation import require_non_blank_text, utc_now

STARTED = "lesson.started"
ENDED = "lesson.ended"
_PREFIX = "class/"
_SUFFIX = "/lessons"

LessonServer = AppendServer


class LessonError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class LessonRef:
    """老师在讲台上讲的一节 Lesson，和这个班从头到尾用的那一版。"""

    lesson_id: str
    title: str
    version_id: str

    def value(self) -> dict[str, str]:
        return {"lessonId": self.lesson_id, "title": self.title, "versionId": self.version_id}


@dataclass(frozen=True, slots=True)
class LessonRun:
    """一个班上的一节课：讲一份 Lesson，或者带着全班做一个 Playground。"""

    run_id: str
    class_id: str
    teacher: str
    playground_id: str | None
    version_id: str | None
    started_at: str
    ended_at: str | None = None
    lesson: LessonRef | None = None
    private_version: str | None = None

    def value(self) -> dict[str, object]:
        return {
            "runId": self.run_id,
            "classId": self.class_id,
            "teacher": self.teacher,
            **({} if self.playground_id is None else {"playgroundId": self.playground_id}),
            **({} if self.version_id is None else {"versionId": self.version_id}),
            **({} if self.lesson is None else {"lesson": self.lesson.value()}),
            "startedAt": self.started_at,
            "endedAt": self.ended_at,
        }


class LessonRuns:
    def __init__(self, server: AppendServer, clock: Callable[[], str] = utc_now) -> None:
        self._server = server
        self._store = server.store
        self._clock = clock
        self._lock = threading.Lock()
        self._projector = LogCursorProjector()
        self._by_class: dict[str, dict[str, LessonRun]] = {}
        self._by_id: dict[str, LessonRun] = {}

    def start(
        self, class_id: str, teacher: str, playground_id: str, version_id: str
    ) -> LessonRun:
        require_non_blank_text(version_id, "versionId", error_type=LessonError)
        return self._start(
            class_id, teacher, {"playgroundId": playground_id, "versionId": version_id}
        )

    def start_lesson(
        self,
        class_id: str,
        teacher: str,
        lesson: LessonRef,
        private_version: str | None = None,
    ) -> LessonRun:
        taught: dict[str, object] = {"lesson": lesson.value()}
        if private_version is not None:
            taught["privateVersion"] = private_version
        return self._start(class_id, teacher, taught)

    def _start(self, class_id: str, teacher: str, taught: Mapping[str, object]) -> LessonRun:
        """一个班同一时间只上一节课：还开着的那节先结束。"""
        with self._lock:
            self._catch_up_class(class_id)
            for run in tuple(self._by_class.get(class_id, {}).values()):
                if run.ended_at is None:
                    self._write(
                        class_id,
                        {"type": ENDED, "runId": run.run_id, "endedAt": self._clock()},
                    )
            run_id = f"l-{secrets.token_hex(6)}"
            self._write(
                class_id,
                {
                    "type": STARTED,
                    "runId": run_id,
                    "teacher": teacher,
                    **taught,
                    "startedAt": self._clock(),
                },
            )
            self._catch_up_class(class_id)
            return self._by_class[class_id][run_id]

    def end(self, run: LessonRun) -> LessonRun:
        with self._lock:
            ended = replace(run, ended_at=self._clock())
            self._write(
                run.class_id, {"type": ENDED, "runId": run.run_id, "endedAt": ended.ended_at}
            )
            self._catch_up_class(run.class_id)
            return ended

    def get(self, run_id: str) -> LessonRun | None:
        with self._lock:
            known = self._by_id.get(run_id)
            if known is not None:
                self._catch_up_class(known.class_id)
                return self._by_id.get(run_id)
            self._catch_up_all()
            return self._by_id.get(run_id)

    def active(self, class_ids: frozenset[str] | None = None) -> tuple[LessonRun, ...]:
        with self._lock:
            self._catch_up_all()
            classes = (
                sorted(self._by_class)
                if class_ids is None
                else sorted(class_ids & self._by_class.keys())
            )
            return tuple(
                run
                for class_id in classes
                for run in self._by_class[class_id].values()
                if run.ended_at is None
            )

    def all(self) -> tuple[LessonRun, ...]:
        with self._lock:
            self._catch_up_all()
            return tuple(
                run
                for class_id in sorted(self._by_class)
                for run in self._by_class[class_id].values()
            )

    def _catch_up_all(self) -> None:
        for log_id in sorted(self._store.log_ids()):
            if log_id.startswith(_PREFIX) and log_id.endswith(_SUFFIX):
                class_id = log_id[len(_PREFIX) : -len(_SUFFIX)]
                if class_id and "/" not in class_id:
                    self._catch_up_class(class_id)

    def _catch_up_class(self, class_id: str) -> None:
        log_id = f"{_PREFIX}{class_id}{_SUFFIX}"

        def apply_record(record: ReplicatedRecord) -> None:
            runs = self._by_class.setdefault(class_id, {})
            data = record.data
            if not isinstance(data, Mapping):
                raise LessonError("lesson record must be an object")
            run_id = require_non_blank_text(data.get("runId"), "runId", error_type=LessonError)
            if data.get("type") == STARTED:
                raw_version = data.get("versionId")
                lesson = None if data.get("lesson") is None else _lesson(data["lesson"])
                run = LessonRun(
                    run_id,
                    class_id,
                    require_non_blank_text(data.get("teacher"), "teacher", error_type=LessonError),
                    None
                    if lesson is not None
                    else require_non_blank_text(
                        data.get("playgroundId"), "playgroundId", error_type=LessonError
                    ),
                    None
                    if raw_version is None
                    else require_non_blank_text(
                        raw_version, "versionId", error_type=LessonError
                    ),
                    require_non_blank_text(
                        data.get("startedAt"), "startedAt", error_type=LessonError
                    ),
                    lesson=lesson,
                    private_version=None
                    if "privateVersion" not in data
                    else require_non_blank_text(
                        data["privateVersion"], "privateVersion", error_type=LessonError
                    ),
                )
                runs[run_id] = self._by_id[run_id] = run
            elif data.get("type") == ENDED and run_id in runs:
                ended = replace(
                    runs[run_id],
                    ended_at=require_non_blank_text(
                        data.get("endedAt"), "endedAt", error_type=LessonError
                    ),
                )
                runs[run_id] = self._by_id[run_id] = ended

        self._projector.catch_up_log(self._store, log_id, apply_record)

    def _write(self, class_id: str, data: Mapping[str, object]) -> None:
        append_locked(self._server, f"{_PREFIX}{class_id}{_SUFFIX}", data)


def _lesson(value: object) -> LessonRef:
    if not isinstance(value, Mapping):
        raise LessonError("lesson must be an object")
    return LessonRef(
        *(
            require_non_blank_text(value.get(key), f"lesson.{key}", error_type=LessonError)
            for key in ("lessonId", "title", "versionId")
        )
    )
