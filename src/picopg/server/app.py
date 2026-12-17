from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

from picopg.replica import ReplicaLogStore
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.ai import CourseAgent, CourseDiagnose, CourseFollow, CourseHint, CourseDebrief
from picopg.server.ai.access import AiAccess
from picopg.server.ai.budget import AiBudget
from picopg.server.ai.http import dispatch_ai
from picopg.server.assignments.service import AssignmentService
from picopg.server.analysis import LearningAnalysisLogRule
from picopg.server.auth.http import dispatch_session
from picopg.server.auth.limiter import LoginLimiter
from picopg.server.auth.model import (
    CompositeAuthenticator,
    CompositeReplicaDirectory,
    PrincipalAccount,
    PrincipalLogAuthorization,
    PrincipalSession,
    StaticAuthenticator,
    StaticReplicaDirectory,
)
from picopg.server.auth.registry import FileSessionRegistry
from picopg.server.classroom.http import dispatch_classroom
from picopg.server.client_log import ClientLogLimiter, dispatch_client_log
from picopg.server.classroom.roster import ClassRosterRepository
from picopg.server.common.workers import ServerWorkerThread
from picopg.server.drafts.protocol import DraftLogRule
from picopg.server.learner import LearnerProfiles
from picopg.server.lessons import LessonIndex
from picopg.server.lessons.http import dispatch_lessons
from picopg.server.live.broker import Broker
from picopg.server.live.http import dispatch_live
from picopg.server.live.published import PublishedLessons
from picopg.server.live.runs import LessonRuns
from picopg.server.live.service import LiveService
from picopg.server.drafts.worker import DraftRequestConsumer, draft_request_logs, is_draft_request_log
from picopg.server.playgrounds.http import dispatch_playground
from picopg.server.playgrounds.packages import FilePackageStore, PackageAdapter
from picopg.server.playgrounds.releases import (
    PLAYGROUND_RELEASES_LOG_ID,
    PlaygroundLogRule,
    PlaygroundPublisher,
)
from picopg.server.replication import (
    logger,
    LogBinding,
    ResponseSent,
    ReplicaHttpServer,
    ReplicaRequestHandler,
)
from picopg.server.review.comments import CommentPublisher
from picopg.server.review.drafts import ReviewDrafts
from picopg.server.review.http import dispatch_review
from picopg.server.review.teacher import dispatch_teacher
from picopg.server.submissions.http import dispatch_submissions
from picopg.server.submissions.logs import (
    SubmissionLogRule,
    is_request_log,
    request_logs as submission_request_logs,
)
from picopg.server.submissions.reader import SubmissionReader
from picopg.server.submissions.worker import SubmissionRequestConsumer, SubmissionTagWriter
from picopg.server.teacher.http import dispatch_teacher_assignments
from picopg.server.teacher.reviews import dispatch_teacher_reviews


class PicoPGHttpServer(ReplicaHttpServer):
    def __init__(
        self,
        address: tuple[str, int],
        store: ReplicaLogStore,
        token: str,
        package_root: Path,
        bindings: Iterable[LogBinding] | None = None,
        package_adapter: PackageAdapter | None = None,
        principal_sessions: Iterable[PrincipalSession] = (),
        principal_accounts: Iterable[PrincipalAccount] = (),
        session_registry: FileSessionRegistry | None = None,
        secure_cookies: bool = True,
        submission_tag_writer: SubmissionTagWriter | None = None,
        course_agent: CourseAgent | None = None,
        ai_access: AiAccess | None = None,
        ai_budget: AiBudget | None = None,
        course_hint: CourseHint | None = None,
        course_diagnose: CourseDiagnose | None = None,
        course_follow: CourseFollow | None = None,
        course_debrief: CourseDebrief | None = None,
        worker_state: Path | None = None,
    ) -> None:
        self.workers: tuple[ServerWorkerThread, ...] = ()
        sessions = tuple(principal_sessions)
        accounts = tuple(principal_accounts)
        if accounts and session_registry is None:
            raise ValueError("principal accounts require a Session registry")
        if any(session.grants.get(PLAYGROUND_RELEASES_LOG_ID) == "append" for session in sessions):
            raise ValueError(f"{PLAYGROUND_RELEASES_LOG_ID!r} is server-owned and read-only")
        exposed = list(bindings or ())
        release_access = next(
            (access for log_id, access in exposed if log_id == PLAYGROUND_RELEASES_LOG_ID),
            None,
        )
        if release_access is None:
            exposed.append((PLAYGROUND_RELEASES_LOG_ID, "read"))
        elif release_access != "read":
            raise ValueError(
                f"{PLAYGROUND_RELEASES_LOG_ID!r} is server-owned and must be read-only"
            )
        authenticators = ([StaticAuthenticator(sessions)] if sessions else []) + (
            [session_registry] if session_registry is not None else []
        )
        directories = ([StaticReplicaDirectory(sessions)] if sessions else []) + (
            [session_registry] if session_registry is not None else []
        )
        authenticator = CompositeAuthenticator(authenticators) if authenticators else None
        directory = CompositeReplicaDirectory(directories)
        rules = (
            PlaygroundLogRule(),
            DraftLogRule(),
            SubmissionLogRule(),
            LearningAnalysisLogRule(),
        )
        authorization = (
            PrincipalLogAuthorization(
                sessions,
                directory,
                accounts,
                rules,
            )
            if authenticators
            else None
        )
        super().__init__(
            address,
            store,
            token,
            bindings=exposed,
            handler_class=PicoRequestHandler,
            authenticator=authenticator,
            log_authorization=authorization,
            operator_authenticator=(
                session_registry.authenticate_operator if session_registry is not None else None
            ),
        )
        self.principal_accounts = accounts
        self.session_registry = session_registry
        self.secure_cookies = secure_cookies
        self.course_agent = course_agent
        self.course_hint = course_hint
        self.course_diagnose = course_diagnose
        self.course_follow = course_follow
        self.course_debrief = course_debrief
        # 学生代码会发给模型：默认谁都不发，由运营者按账号打开。
        self.ai_access = ai_access or AiAccess()
        # 预算挂在每个模型上（config 装配时），这里留着给运维查看用量。
        self.ai_budget = ai_budget or AiBudget()
        self.client_log_limiter = ClientLogLimiter()
        self.login_limiter = LoginLimiter()
        self.playgrounds = PlaygroundPublisher(
            self, FilePackageStore(package_root), package_adapter
        )
        self.comments = CommentPublisher(self)
        self.review_drafts = ReviewDrafts(self)
        self.lessons = LessonIndex(self.playgrounds)
        self.learners = LearnerProfiles(self.store, self.lessons.knowledge)
        self.submissions = SubmissionReader(self.store)
        self.class_rosters = ClassRosterRepository(
            self,
            (principal.principal_id for principal in (*sessions, *accounts)),
        )
        self.assignments = AssignmentService(self, self.class_rosters.directory, self.playgrounds.catalog)
        # 课堂的在线状态、消息与此刻给全班看的样子只在内存里：实时上课要求 picopg 单进程运行。
        lesson_packages = FilePackageStore(package_root.parent / "lessons")
        self.live = LiveService(
            LessonRuns(self), Broker(), self.class_rosters.directory, self.playgrounds.catalog,
            lesson_packages, package_root.parent / "lesson-work", PublishedLessons(self, lesson_packages),
        )
        worker_bindings = dict(self.bindings)
        request_logs = tuple(
            sorted(
                set(draft_request_logs(worker_bindings))
                | {log_id for log_id in self.store.log_ids() if is_draft_request_log(log_id)}
            )
        )
        self.draft_consumer = DraftRequestConsumer(
            self.store,
            request_logs,
            lambda log_id, head: self.broadcast(log_id, head),
            None if worker_state is None else worker_state / "drafts.json",
        )
        consumers = [self.draft_consumer]
        self.submission_consumer = None
        if submission_tag_writer is not None:
            submission_logs = tuple(
                sorted(
                    set(submission_request_logs(worker_bindings))
                    | {log_id for log_id in self.store.log_ids() if is_request_log(log_id)}
                )
            )
            self.submission_consumer = SubmissionRequestConsumer(
                self.store,
                submission_logs,
                submission_tag_writer,
                lambda log_id, head: self.broadcast(log_id, head),
                assignment=self.assignments.latest,
            )
            consumers.append(self.submission_consumer)
        # 草稿与提交各一个线程：提交要跑 git，不能让正在编辑的学生排在它后面。
        self.workers = tuple(ServerWorkerThread((consumer,)) for consumer in consumers)
        for worker in self.workers:
            worker.start()

    def append_and_broadcast(self, log_id, expected_head, records):
        result = super().append_and_broadcast(log_id, expected_head, records)
        if result.kind == "accepted" and self.workers:
            if is_draft_request_log(log_id):
                self.draft_consumer.add_request_log(log_id)
            if self.submission_consumer is not None and is_request_log(log_id):
                self.submission_consumer.add_request_log(log_id)
            for worker in self.workers:
                worker.notify_append(log_id)
        return result

    def server_close(self) -> None:
        for worker in self.workers or ():
            worker.close()
        super().server_close()


class PicoRequestHandler(ReplicaRequestHandler):
    server: PicoPGHttpServer

    def _dispatch(self) -> None:
        """HTTP 的错误契约在这里，各功能不再各写一份：响应已写出就结束；坏输入（ValueError，含 InvalidReplicaData）是 400；
        其余意外记下来回 500。功能只映射自己领域的错误码（例如 submission.invalid），那是给客户端的契约。"""
        try:
            self._dispatch_feature()
        except ResponseSent:
            pass
        except ValueError as error:
            self.error(400, "request.invalid", str(error))
        except Exception:
            logger.exception("request failed")
            self.error(500, "server.failure", "server failure")

    def _dispatch_feature(self) -> None:
        path = urlsplit(self.path).path
        if dispatch_session(self, path):
            return
        if dispatch_ai(self, path):
            return
        if dispatch_client_log(self, path):
            return
        if dispatch_submissions(self, path):
            return
        if dispatch_classroom(self, path):
            return
        if dispatch_teacher_assignments(self, path):
            return
        if dispatch_live(self, path):
            return
        if dispatch_teacher_reviews(self, path):
            return
        if dispatch_teacher(self, path):
            return
        if dispatch_review(self, path):
            return
        if dispatch_playground(self, path):
            return
        if dispatch_lessons(self, path):
            return
        super()._dispatch()


def build_server(
    data_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8001,
    token: str,
    bindings: list[tuple[str, str]] | None = None,
    principal_sessions: list[PrincipalSession] | None = None,
    principal_accounts: list[PrincipalAccount] | None = None,
    secure_cookies: bool = True,
    submission_tag_writer: SubmissionTagWriter | None = None,
    course_agent: CourseAgent | None = None,
    ai_access: AiAccess | None = None,
    ai_budget: AiBudget | None = None,
    course_hint: CourseHint | None = None,
    course_diagnose: CourseDiagnose | None = None,
    course_follow: CourseFollow | None = None,
    course_debrief: CourseDebrief | None = None,
) -> PicoPGHttpServer:
    store = FileReplicaLogStore(data_dir / "replica")
    return PicoPGHttpServer(
        (host, port),
        store,
        token,
        data_dir / "packages",
        bindings=bindings,
        principal_sessions=principal_sessions or (),
        principal_accounts=principal_accounts or (),
        session_registry=FileSessionRegistry(data_dir / "auth" / "sessions.json"),
        secure_cookies=secure_cookies,
        submission_tag_writer=submission_tag_writer,
        course_agent=course_agent,
        ai_access=ai_access,
        ai_budget=ai_budget,
        course_hint=course_hint,
        course_diagnose=course_diagnose,
        course_follow=course_follow,
        course_debrief=course_debrief,
        worker_state=data_dir / "workers",
    )
