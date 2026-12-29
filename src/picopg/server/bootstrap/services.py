"""Every service of the Server, built from one LogWriter: no HTTP here, so they also run without a socket."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from picopg.server.application.teacher_workspace import TeacherWorkspaceService
from picopg.server.domains.ai import AiAccess, AiServices
from picopg.server.domains.assignments.model import LessonSource
from picopg.server.domains.assignments.service import AssignmentService
from picopg.server.domains.classroom.roster import ClassRosterRepository
from picopg.server.domains.content.lessons import LessonIndex
from picopg.server.domains.content.packages import PackageAdapter
from picopg.server.domains.content.releases import PlaygroundPublisher
from picopg.server.domains.learner import LearnerProfiles
from picopg.server.domains.live.broker import Broker
from picopg.server.domains.live.published import PublishedLessons
from picopg.server.domains.live.runs import LessonRuns
from picopg.server.domains.live.service import LiveService
from picopg.server.domains.review.comments import CommentPublisher
from picopg.server.domains.review.drafts import ReviewDrafts
from picopg.server.domains.submissions.reader import SubmissionReader
from picopg.server.platform.persistence.packages import FilePackageStore
from picopg.server.platform.persistence.writer import LogWriter


@dataclass(frozen=True, slots=True)
class Services:
    """不可变：换掉其中一个要 dataclasses.replace 出新的一份，再交给 Server 挂上。"""

    log: LogWriter
    playgrounds: PlaygroundPublisher
    lessons: LessonIndex
    learners: LearnerProfiles
    submissions: SubmissionReader
    comments: CommentPublisher
    review_drafts: ReviewDrafts
    class_rosters: ClassRosterRepository
    assignments: AssignmentService
    live: LiveService
    ai: AiServices
    ai_access: AiAccess

    def teacher_workspace(self) -> TeacherWorkspaceService:
        return TeacherWorkspaceService(
            store=self.log.store,
            class_rosters=self.class_rosters,
            playgrounds=self.playgrounds,
            lessons=self.lessons,
            learners=self.learners,
            assignments=self.assignments,
            submissions=self.submissions,
            comments=self.comments,
            review_drafts=self.review_drafts,
            ai_access=self.ai_access,
            course_agent=self.ai.course_agent,
        )


def build_services(
    log: LogWriter,
    package_root: Path,
    known_principals: Iterable[str],
    *,
    package_adapter: PackageAdapter | None = None,
    ai: AiServices | None = None,
    ai_access: AiAccess | None = None,
    submittable: Callable[[str], bool] = lambda _playground_id: False,
) -> Services:
    playgrounds = PlaygroundPublisher(log, FilePackageStore(package_root), package_adapter)
    lessons = LessonIndex(playgrounds)
    class_rosters = ClassRosterRepository(log, known_principals)
    # 课堂的在线状态、消息与此刻给全班看的样子只在内存里：实时上课要求 picopg 单进程运行。
    lesson_packages = FilePackageStore(package_root.parent / "lessons")
    runs = LessonRuns(log)
    live = LiveService(
        runs,
        Broker(),
        class_rosters.directory,
        playgrounds.catalog,
        lesson_packages,
        package_root.parent / "lesson-work",
        PublishedLessons(log, lesson_packages),
    )

    def lesson_of(class_id: str, run_id: str) -> LessonSource | None:
        run = runs.get(run_id)
        if run is None or run.class_id != class_id or run.lesson is None:
            return None
        return LessonSource(run.run_id, run.lesson.lesson_id, run.lesson.version_id)

    return Services(
        log=log,
        playgrounds=playgrounds,
        lessons=lessons,
        learners=LearnerProfiles(log.store, lessons.knowledge),
        submissions=SubmissionReader(log.store),
        comments=CommentPublisher(log),
        review_drafts=ReviewDrafts(log),
        class_rosters=class_rosters,
        assignments=AssignmentService(
            log,
            class_rosters.directory,
            playgrounds.catalog,
            submittable=submittable,
            lesson=lesson_of,
        ),
        live=live,
        ai=ai or AiServices(),
        # 学生代码会发给模型：默认谁都不发，由运营者按账号打开。
        ai_access=ai_access or AiAccess(),
    )
