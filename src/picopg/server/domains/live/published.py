"""Lessons a teacher has published: the version each one is at now, kept in a Log no client replicates.

The package holds the teacher's own copy, speaker notes included, so only that teacher reads it here.
A class never reads it: starting a lesson stores the class's own version, without the notes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from picopg.server.domains.live.package import read_package
from picopg.server.domains.live.runs import LessonError
from picopg.server.platform.ids import encode_component
from picopg.server.platform.persistence.appender import AppendServer, append_locked
from picopg.server.platform.persistence.packages import FilePackageStore
from picopg.server.platform.persistence.reads import read_all
from picopg.server.platform.validation import utc_now

PUBLISHED = "lesson.published"
WITHDRAWN = "lesson.withdrawn"


class LessonConflict(LessonError):
    """这个名下已经是另一版：老师没看到它就要盖过去。"""


@dataclass(frozen=True, slots=True)
class PublishedLesson:
    lesson_id: str
    title: str
    version_id: str
    published_at: str

    def value(self) -> dict[str, str]:
        return {
            "lessonId": self.lesson_id,
            "title": self.title,
            "versionId": self.version_id,
            "publishedAt": self.published_at,
        }


class PublishedLessons:
    """LiveService serializes publication changes with starting and ending lessons."""

    def __init__(
        self,
        server: AppendServer,
        packages: FilePackageStore,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        self._server = server
        self._store = server.store
        self._packages = packages
        self._clock = clock

    def of(self, teacher: str) -> tuple[PublishedLesson, ...]:
        """每节课最新的一版，新发布的在前；撤下的不在里面。"""
        found: dict[str, PublishedLesson] = {}
        for record in read_all(self._store, _log_id(teacher)):
            data = record.data
            if not isinstance(data, Mapping):
                continue
            if data.get("type") == WITHDRAWN:
                found.pop(str(data["lessonId"]), None)
            if data.get("type") != PUBLISHED:
                continue
            lesson = PublishedLesson(
                str(data["lessonId"]),
                str(data["title"]),
                str(data["versionId"]),
                str(data["publishedAt"]),
            )
            found.pop(lesson.lesson_id, None)
            found[lesson.lesson_id] = lesson
        return tuple(reversed(found.values()))

    def publish(
        self, teacher: str, package: Mapping[str, object], replaces: object
    ) -> PublishedLesson:
        """replaces 是老师看到的、这节课此刻的版本，还没发布过是 None。"""
        read = read_package(package)
        current = next((item for item in self.of(teacher) if item.lesson_id == read.lesson_id), None)
        if current is not None and current.version_id == read.version_id:
            return current
        if replaces != (None if current is None else current.version_id):
            raise LessonConflict("this lesson was published from somewhere else")
        self._packages.put(read.lesson_id, read.version_id, read.payload)
        lesson = PublishedLesson(read.lesson_id, read.title, read.version_id, self._clock())
        append_locked(self._server, _log_id(teacher), {"type": PUBLISHED, **lesson.value()})
        return lesson

    def withdraw(self, teacher: str, lesson_id: str) -> None:
        append_locked(
            self._server,
            _log_id(teacher),
            {"type": WITHDRAWN, "lessonId": lesson_id, "withdrawnAt": self._clock()},
        )

    def read(self, teacher: str, lesson_id: str) -> bytes | None:
        lesson = next((item for item in self.of(teacher) if item.lesson_id == lesson_id), None)
        return None if lesson is None else self._packages.read(lesson.lesson_id, lesson.version_id)


def _log_id(teacher: str) -> str:
    return f"teacher/{encode_component(teacher, 'teacher')}/lessons"
