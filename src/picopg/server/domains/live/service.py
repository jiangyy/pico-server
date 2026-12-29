"""Who may open, join and talk in a live lesson."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from picopg.server.domains.classroom.roster import TeachingDirectory
from picopg.server.domains.content.releases import PlaygroundRelease
from picopg.server.domains.live.broker import Broker
from picopg.server.domains.live.demos import Demonstrations, Outline
from picopg.server.domains.live.evidence import Collections
from picopg.server.domains.live.package import public_design, read_package, read_public_package
from picopg.server.domains.live.published import LessonConflict, PublishedLesson, PublishedLessons
from picopg.server.domains.live.runs import LessonError, LessonRef, LessonRun, LessonRuns
from picopg.server.domains.live.stage import LessonViews
from picopg.server.platform.persistence.packages import FilePackageStore
from picopg.server.platform.validation import require_non_blank_text


class LessonNotFound(LessonError):
    pass


class NotTheTeacher(LessonError):
    """在这个班里，但不是教这个班的。"""


class LessonInClass(LessonError):
    """正在上的课还动不得。"""


class LiveService:
    def __init__(
        self,
        runs: LessonRuns,
        broker: Broker,
        directory: Callable[[], TeachingDirectory],
        releases: Callable[[], Iterable[PlaygroundRelease]],
        designs: FilePackageStore | None = None,
        work: Path | None = None,
        published: PublishedLessons | None = None,
    ) -> None:
        self._lifecycle = threading.Lock()
        self.runs = runs
        self.broker = broker
        self._directory = directory
        self._releases = releases
        #: 上过的每一版 Lesson，按内容存：一节课从头到尾、每台设备都读同一份。
        self._designs = designs
        self._published = published
        self.views = LessonViews()
        self._demos = Demonstrations(work.parent / "lesson-demos") if work else None
        self.work = Collections(work) if work else None

    def collections(self) -> Collections:
        if self.work is None:
            raise LessonError("collected work is not kept here")
        return self.work

    def start(self, teacher: str, body: object) -> LessonRun:
        with self._lifecycle:
            return self._start(teacher, body)

    def _start(self, teacher: str, body: object) -> LessonRun:
        if isinstance(body, Mapping) and ("design" in body or "privateDesign" in body):
            return self._start_lesson(teacher, body)
        if (
            not isinstance(body, Mapping)
            or not set(body) <= {"classId", "playgroundId", "versionId"}
            or not {"classId", "playgroundId"} <= set(body)
        ):
            raise LessonError("body must contain classId and playgroundId")
        class_id = require_non_blank_text(body.get("classId"), "classId", error_type=LessonError)
        playground_id = require_non_blank_text(
            body["playgroundId"], "playgroundId", error_type=LessonError
        )
        if class_id not in self._taught(teacher):
            raise LessonNotFound("class is not yours")
        release = next(
            (item for item in self._releases() if item.playground_id == playground_id), None
        )
        if release is None:
            raise LessonError("playground is not published")
        requested_version = body.get("versionId")
        if requested_version is not None:
            version_id = require_non_blank_text(
                requested_version, "versionId", error_type=LessonError
            )
            if version_id != release.version_id:
                raise LessonError("playground version is not current")
        else:
            version_id = release.version_id
        return self._opened(
            class_id, lambda: self.runs.start(class_id, teacher, playground_id, version_id)
        )

    def _start_lesson(self, teacher: str, body: Mapping[str, object]) -> LessonRun:
        class_id = require_non_blank_text(body.get("classId"), "classId", error_type=LessonError)
        if class_id not in self._taught(teacher):
            raise LessonNotFound("class is not yours")
        if self._designs is None:
            raise LessonError("this server does not keep lessons")
        private_version = None
        if "privateDesign" in body:
            design = body["privateDesign"]
            if (
                set(body) != {"classId", "privateDesign", "aids", "published"}
                or not isinstance(design, Mapping)
                or not isinstance(body["published"], bool)
            ):
                raise LessonError("invalid private lesson")
            private = read_package({"design": design, "aids": body["aids"]})
            if body["published"] and not any(
                item.lesson_id == private.lesson_id and item.version_id == private.version_id
                for item in self.published(teacher)
            ):
                raise LessonConflict("published lesson changed")
            private_version = private.version_id
            self._designs.put(private.lesson_id, private_version, private.payload)
            body = {"design": public_design(design), "aids": body["aids"]}
        elif set(body) - {"aids"} != {"classId", "design"}:
            raise LessonError("body must contain classId and design, and may carry aids")
        package = read_public_package(body)
        self._designs.put(package.lesson_id, package.version_id, package.payload)
        lesson = LessonRef(package.lesson_id, package.title, package.version_id)
        return self._opened(
            class_id, lambda: self.runs.start_lesson(class_id, teacher, lesson, private_version)
        )

    def _opened(self, class_id: str, start: Callable[[], LessonRun]) -> LessonRun:
        """新的一节开了，原来那节的每一路流也要收到下课。"""
        before = self.runs.active(frozenset((class_id,)))
        started = start()
        for run in before:
            self._closed(run.run_id)
        return started

    def _closed(self, run_id: str) -> None:
        self.broker.end(run_id)
        self.views.drop(run_id)

    def design(self, run: LessonRun) -> bytes:
        if run.lesson is None or self._designs is None:
            raise LessonNotFound("this class has no shared lesson")
        return self._designs.read(run.lesson.lesson_id, run.lesson.version_id)

    def teacher_design(self, teacher: str, run_id: str) -> bytes:
        run = self.presenting(teacher, run_id)
        if run.teacher == teacher and run.lesson and run.private_version and self._designs:
            return self._designs.read(run.lesson.lesson_id, run.private_version)
        return self.design(run)

    def published(self, teacher: str) -> tuple[PublishedLesson, ...]:
        return self._mine(teacher).of(teacher)

    def publish(self, teacher: str, body: object) -> PublishedLesson:
        if not isinstance(body, Mapping) or set(body) != {"design", "aids", "replaces"}:
            raise LessonError("body must contain design, aids and replaces")
        with self._lifecycle:
            return self._mine(teacher).publish(teacher, body, body["replaces"])

    def withdraw(self, teacher: str, lesson_id: str, version: str) -> None:
        with self._lifecycle:
            published = self._mine(teacher)
            current = next(
                (item for item in published.of(teacher) if item.lesson_id == lesson_id), None
            )
            if current is None:
                raise LessonNotFound("lesson not found")
            if current.version_id != version:
                raise LessonConflict("published lesson changed")
            if any(
                run.teacher == teacher and run.lesson and run.lesson.lesson_id == lesson_id
                for run in self.runs.active()
            ):
                raise LessonInClass("this lesson is being taught")
            published.withdraw(teacher, lesson_id)

    def published_package(self, teacher: str, lesson_id: str) -> bytes:
        package = self._mine(teacher).read(teacher, lesson_id)
        if package is None:
            raise LessonNotFound("lesson not found")
        return package

    def _mine(self, teacher: str) -> PublishedLessons:
        """教着班的人才有自己的课；学生不知道有这回事。"""
        if self._published is None or not self._taught(teacher):
            raise LessonNotFound("no lessons here")
        return self._published

    def presenting(self, principal: str, run_id: str) -> LessonRun:
        """讲这节课的人；在这个班里的学生是 NotTheTeacher，别的人连有这节课都不知道。"""
        try:
            run = self.teaching(principal, run_id)
        except LessonNotFound:
            self.attending(principal, run_id)
            raise NotTheTeacher("only the teacher presents") from None
        if run.lesson is None:
            raise LessonNotFound("this class has no shared lesson")
        return run

    def end(self, teacher: str, run_id: str) -> LessonRun:
        with self._lifecycle:
            run = self.teaching(teacher, run_id)
            ended = self.runs.end(run)
            self._closed(run_id)
            return ended

    def taught(self, teacher: str) -> tuple[LessonRun, ...]:
        """我的班上讲过和正在讲的每一节 Lesson，新的在前。"""
        classes = self._taught(teacher)
        ordered = sorted(self.runs.all(), key=lambda item: item.started_at, reverse=True)
        return tuple(run for run in ordered if run.lesson and run.class_id in classes)

    def _examples(self) -> Demonstrations:
        if self._demos is None:
            raise LessonNotFound("no classroom examples here")
        return self._demos

    def _outline(self, run: LessonRun) -> Outline:
        return Outline(json.loads(self.design(run)))

    def save_examples(self, teacher: str, run_id: str, body: object) -> None:
        """讲台上变了的几帧并进草稿；下课以后、换了别的窗口讲以后都不再收。"""
        if not isinstance(body, Mapping) or set(body) != {"presenter", "frames"}:
            raise LessonError("body must contain presenter and frames")
        presenter = require_non_blank_text(body["presenter"], "presenter", error_type=LessonError)
        with self._lifecycle:
            run = self.presenting(teacher, run_id)
            self.views.check_presenter(run_id, presenter)
            frames = self._outline(run).frames(body["frames"])
            snapshot = self._examples().merge(run_id, run.draft, frames)
            if snapshot != run.draft:
                self.runs.keep_draft(run, snapshot)

    def examples(self, run: LessonRun, draft: bool = False) -> dict[str, object]:
        """老师核对过的那一份；还没核对过，或者点名要草稿时，是课上留下的。"""
        snapshot = run.draft if draft or run.checked is None else run.checked
        return {
            "lesson": run.value(),
            "package": json.loads(self.design(run)),
            "frames": self._examples().read(run.run_id, snapshot),
            "scopes": list(run.scopes),
            "revision": run.revision,
            "published": run.released_at is not None,
        }

    def release(self, teacher: str, run_id: str, body: object) -> dict[str, object]:
        """发布、再次发布或撤下。frames 只带核对时改过的几帧，接在 replaces 那一版读到的示范上。"""
        with self._lifecycle:
            run = self.archived(teacher, run_id)
            withdraw = isinstance(body, Mapping) and set(body) == {"replaces", "withdraw"}
            if not withdraw and (
                not isinstance(body, Mapping) or set(body) != {"replaces", "frames", "scopes"}
            ):
                raise LessonError("body must contain replaces, with frames and scopes or withdraw")
            if withdraw and body["withdraw"] is not True:
                raise LessonError("withdraw must be true")
            if run.ended_at is None:
                raise LessonInClass("end the lesson before releasing it")
            if body["replaces"] != run.revision:
                raise LessonConflict("the released lesson changed")
            if withdraw:
                if run.released_at is None:
                    raise LessonConflict("the lesson is not released")
                return self.examples(self.runs.unrelease(run, teacher))
            outline = self._outline(run)
            frames, scopes = outline.frames(body["frames"]), outline.scopes(body["scopes"])
            snapshot = self._examples().merge(run_id, run.checked or run.draft, frames)
            return self.examples(self.runs.release(run, teacher, snapshot, scopes))

    def released(self, student: str) -> tuple[LessonRun, ...]:
        """我的班上发布到课后的每一节，新上的在前。"""
        classes = self._attended(student)
        ordered = sorted(self.runs.all(), key=lambda item: item.started_at, reverse=True)
        return tuple(run for run in ordered if run.released_at and run.class_id in classes)

    def released_examples(self, student: str, run_id: str) -> dict[str, object]:
        run = self.runs.get(run_id)
        if run is None or run.released_at is None or run.class_id not in self._attended(student):
            raise LessonNotFound("lesson not found")
        return self.examples(run)

    def history(self, teacher: str) -> list[dict]:
        if not self.work:
            return []
        return [run.value() for run in self.taught(teacher) if self.work.has_work(run)]

    def archived(self, teacher: str, run_id: str) -> LessonRun:
        run = self.runs.get(run_id)
        if not run or not run.lesson or run.class_id not in self._taught(teacher):
            raise LessonNotFound("lesson not found")
        return run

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

    def roster(self, run: LessonRun) -> list[str]:
        return sorted(
            student
            for roster in self._directory().rosters
            if roster.class_id == run.class_id
            for student in roster.students
        )

    def of_teacher(self, teacher: str) -> tuple[LessonRun, ...]:
        return self.runs.active(self._taught(teacher))

    def of_student(self, student: str) -> tuple[LessonRun, ...]:
        return self.runs.active(self._attended(student))

    def _taught(self, teacher: str) -> frozenset[str]:
        return frozenset(roster.class_id for roster in self._directory().classes_of(teacher))

    def _attended(self, student: str) -> frozenset[str]:
        return frozenset(
            roster.class_id for roster in self._directory().rosters if student in roster.students
        )
