"""Lesson runs: when a teacher opened a live lesson for a class and when it ended, kept in the class's Log."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Protocol

from picopg.server.common.reads import read_all
from picopg.server.common.validation import require_non_blank_text, utc_now
from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord, record_id_of

STARTED = "lesson.started"
ENDED = "lesson.ended"
_PREFIX = "class/"
_SUFFIX = "/lessons"


class LessonError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class LessonRun:
    run_id: str
    class_id: str
    teacher: str
    playground_id: str
    started_at: str
    ended_at: str | None = None

    def value(self) -> dict[str, object]:
        return {
            "runId": self.run_id, "classId": self.class_id, "teacher": self.teacher,
            "playgroundId": self.playground_id, "startedAt": self.started_at, "endedAt": self.ended_at,
        }


class LessonServer(Protocol):
    @property
    def store(self) -> ReplicaLogStore: ...

    def append_and_broadcast(
        self, log_id: str, expected_head: Position | None, records: tuple[ReplicatedRecord, ...]
    ) -> object: ...


class LessonRuns:
    def __init__(self, server: LessonServer, clock: Callable[[], str] = utc_now) -> None:
        self._server = server
        self._store = server.store
        self._clock = clock
        self._lock = threading.Lock()

    def start(self, class_id: str, teacher: str, playground_id: str) -> LessonRun:
        """一个班同一时间只上一节课：还开着的那节先结束。"""
        with self._lock:
            for run in self._runs(class_id):
                if run.ended_at is None:
                    self._write(class_id, {"type": ENDED, "runId": run.run_id, "endedAt": self._clock()})
            run = LessonRun(f"l-{secrets.token_hex(6)}", class_id, teacher, playground_id, self._clock())
            self._write(class_id, {
                "type": STARTED, "runId": run.run_id, "teacher": teacher,
                "playgroundId": playground_id, "startedAt": run.started_at,
            })
            return run

    def end(self, run: LessonRun) -> LessonRun:
        with self._lock:
            ended = replace(run, ended_at=self._clock())
            self._write(run.class_id, {"type": ENDED, "runId": run.run_id, "endedAt": ended.ended_at})
            return ended

    def get(self, run_id: str) -> LessonRun | None:
        return next((run for run in self.all() if run.run_id == run_id), None)

    def active(self, class_ids: frozenset[str] | None = None) -> tuple[LessonRun, ...]:
        return tuple(
            run for run in self.all()
            if run.ended_at is None and (class_ids is None or run.class_id in class_ids)
        )

    def all(self) -> tuple[LessonRun, ...]:
        runs: list[LessonRun] = []
        for log_id in sorted(self._store.log_ids()):
            if log_id.startswith(_PREFIX) and log_id.endswith(_SUFFIX):
                runs.extend(self._runs(log_id[len(_PREFIX):-len(_SUFFIX)]))
        return tuple(runs)

    def _runs(self, class_id: str) -> list[LessonRun]:
        runs: dict[str, LessonRun] = {}
        for record in read_all(self._store, f"{_PREFIX}{class_id}{_SUFFIX}"):
            data = record.data
            if not isinstance(data, Mapping):
                raise LessonError("lesson record must be an object")
            run_id = require_non_blank_text(data.get("runId"), "runId", error_type=LessonError)
            if data.get("type") == STARTED:
                runs[run_id] = LessonRun(
                    run_id, class_id,
                    require_non_blank_text(data.get("teacher"), "teacher", error_type=LessonError),
                    require_non_blank_text(data.get("playgroundId"), "playgroundId", error_type=LessonError),
                    require_non_blank_text(data.get("startedAt"), "startedAt", error_type=LessonError),
                )
            elif data.get("type") == ENDED and run_id in runs:
                runs[run_id] = replace(runs[run_id], ended_at=require_non_blank_text(
                    data.get("endedAt"), "endedAt", error_type=LessonError
                ))
        return list(runs.values())

    def _write(self, class_id: str, data: Mapping[str, object]) -> None:
        log_id = f"{_PREFIX}{class_id}{_SUFFIX}"
        parent = self._store.head(log_id)
        record = ReplicatedRecord(record_id_of(log_id, parent, (), data), log_id, parent, (), data)
        result = self._server.append_and_broadcast(log_id, parent, (record,))
        if getattr(result, "kind", None) != "accepted":
            raise RuntimeError(f"{log_id} changed during a locked append")
