"""Who may open, join and talk in a live lesson."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from picopg.server.classroom.roster import TeachingDirectory
from picopg.server.common.validation import require_non_blank_text
from picopg.server.live.broker import Broker
from picopg.server.live.runs import LessonError, LessonRun, LessonRuns
from picopg.server.playgrounds.releases import PlaygroundRelease


class LessonNotFound(LessonError):
    pass


class LiveService:
    def __init__(
        self,
        runs: LessonRuns,
        broker: Broker,
        directory: Callable[[], TeachingDirectory],
        releases: Callable[[], Iterable[PlaygroundRelease]],
    ) -> None:
        self.runs = runs
        self.broker = broker
        self._directory = directory
        self._releases = releases

    def start(self, teacher: str, body: object) -> LessonRun:
        if not isinstance(body, Mapping) or not set(body) <= {"classId", "playgroundId", "versionId"} or not {"classId", "playgroundId"} <= set(body):
            raise LessonError("body must contain classId and playgroundId")
        class_id = require_non_blank_text(body["classId"], "classId", error_type=LessonError)
        playground_id = require_non_blank_text(body["playgroundId"], "playgroundId", error_type=LessonError)
        if class_id not in self._taught(teacher):
            raise LessonNotFound("class is not yours")
        release = next((item for item in self._releases() if item.playground_id == playground_id), None)
        if release is None:
            raise LessonError("playground is not published")
        requested_version = body.get("versionId")
        if requested_version is not None:
            version_id = require_non_blank_text(requested_version, "versionId", error_type=LessonError)
            if version_id != release.version_id:
                raise LessonError("playground version is not current")
        else:
            version_id = release.version_id
        return self.runs.start(class_id, teacher, playground_id, version_id)

    def end(self, teacher: str, run_id: str) -> LessonRun:
        run = self.teaching(teacher, run_id)
        ended = self.runs.end(run)
        self.broker.end(run_id)
        return ended

    def teaching(self, teacher: str, run_id: str) -> LessonRun:
        run = self.runs.get(run_id)
        if run is None or run.ended_at is not None or run.class_id not in self._taught(teacher):
            raise LessonNotFound("lesson not found")
        return run

    def attending(self, student: str, run_id: str) -> LessonRun:
        run = self.runs.get(run_id)
        if run is None or run.ended_at is not None or run.class_id not in self._attended(student):
            raise LessonNotFound("lesson not found")
        return run

    def of_teacher(self, teacher: str) -> tuple[LessonRun, ...]:
        return self.runs.active(self._taught(teacher))

    def of_student(self, student: str) -> tuple[LessonRun, ...]:
        return self.runs.active(self._attended(student))

    def _taught(self, teacher: str) -> frozenset[str]:
        return frozenset(roster.class_id for roster in self._directory().classes_of(teacher))

    def _attended(self, student: str) -> frozenset[str]:
        return frozenset(roster.class_id for roster in self._directory().rosters if student in roster.students)
