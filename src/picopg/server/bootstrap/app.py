"""Composition root: instantiates domains, application services, background workers, and role API routers."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from picopg.replica import ReplicaLogStore
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.api.ai import build_ai_router
from picopg.server.api.live import build_live_router
from picopg.server.api.operator import build_operator_routers
from picopg.server.api.session import build_session_router
from picopg.server.api.student import build_student_router
from picopg.server.api.teacher import build_teacher_routers
from picopg.server.application.teacher_workspace import TeacherWorkspaceService
from picopg.server.bootstrap.http_server import (
    LogBinding,
    ReplicaHttpServer,
)
from picopg.server.domains.ai import (
    AiAccess,
    AiBudget,
    AiServices,
    CourseAgent,
    CourseDebrief,
    CourseDiagnose,
    CourseFollow,
    CourseHint,
)
from picopg.server.domains.assignments.service import AssignmentService
from picopg.server.domains.auth.limiter import LoginLimiter
from picopg.server.domains.auth.model import (
    CompositeAuthenticator,
    CompositeReplicaDirectory,
    PrincipalAccount,
    PrincipalLogAuthorization,
    PrincipalSession,
    StaticAuthenticator,
    StaticReplicaDirectory,
)
from picopg.server.domains.auth.registry import FileSessionRegistry
from picopg.server.domains.classroom.roster import ClassRosterRepository
from picopg.server.domains.content.lessons import LessonIndex
from picopg.server.domains.content.packages import PackageAdapter
from picopg.server.domains.content.releases import (
    PLAYGROUND_RELEASES_LOG_ID,
    PlaygroundLogRule,
    PlaygroundPublisher,
)
from picopg.server.domains.drafts.protocol import DraftLogRule
from picopg.server.domains.drafts.worker import (
    DraftRequestConsumer,
    draft_request_logs,
    is_draft_request_log,
)
from picopg.server.domains.learner import LearnerProfiles
from picopg.server.domains.live.broker import Broker
from picopg.server.domains.live.published import PublishedLessons
from picopg.server.domains.live.runs import LessonRuns
from picopg.server.domains.live.service import LiveService
from picopg.server.domains.review.comments import CommentPublisher
from picopg.server.domains.review.drafts import ReviewDrafts
from picopg.server.domains.submissions.logs import (
    SubmissionLogRule,
    is_request_log,
    request_logs as submission_request_logs,
)
from picopg.server.domains.submissions.reader import SubmissionReader
from picopg.server.domains.submissions.worker import (
    SubmissionRequestConsumer,
    SubmissionTagWriter,
)
from picopg.server.domains.telemetry.analysis import LearningAnalysisLogRule
from picopg.server.domains.telemetry.client_log import ClientLogLimiter
from picopg.server.platform.persistence.packages import FilePackageStore
from picopg.server.platform.workers import ServerWorkerThread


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
        if any(
            session.grants.get(PLAYGROUND_RELEASES_LOG_ID) == "append" for session in sessions
        ):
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
            PrincipalLogAuthorization(sessions, directory, accounts, rules)
            if authenticators
            else None
        )
        super().__init__(
            address,
            store,
            token,
            bindings=exposed,
            authenticator=authenticator,
            log_authorization=authorization,
            operator_authenticator=(
                session_registry.authenticate_operator if session_registry is not None else None
            ),
        )

        self.principal_accounts = accounts
        self.session_registry = session_registry
        self.secure_cookies = secure_cookies
        self.login_limiter = LoginLimiter()
        self.client_log_limiter = ClientLogLimiter()
        # 学生代码会发给模型：默认谁都不发，由运营者按账号打开。
        self.ai_access = ai_access or AiAccess()
        # 预算挂在每个模型上（config 装配时），这里留着给运维查看用量。
        self.ai_budget = ai_budget or AiBudget()
        self.ai_services = AiServices(
            course_agent=course_agent,
            course_hint=course_hint,
            course_diagnose=course_diagnose,
            course_follow=course_follow,
            course_debrief=course_debrief,
        )

        self.playgrounds = PlaygroundPublisher(
            self, FilePackageStore(package_root), package_adapter
        )
        self.lessons = LessonIndex(self.playgrounds)
        self.learners = LearnerProfiles(self.store, self.lessons.knowledge)
        self.submissions = SubmissionReader(self.store)
        self.comments = CommentPublisher(self)
        self.review_drafts = ReviewDrafts(self)
        self.class_rosters = ClassRosterRepository(
            self,
            (principal.principal_id for principal in (*sessions, *accounts)),
        )
        self.assignments = AssignmentService(
            self, self.class_rosters.directory, self.playgrounds.catalog
        )
        # 课堂的在线状态、消息与此刻给全班看的样子只在内存里：实时上课要求 picopg 单进程运行。
        lesson_packages = FilePackageStore(package_root.parent / "lessons")
        self.live = LiveService(
            LessonRuns(self),
            Broker(),
            self.class_rosters.directory,
            self.playgrounds.catalog,
            lesson_packages,
            package_root.parent / "lesson-work",
            PublishedLessons(self, lesson_packages),
        )
        self.mount()
        self._start_workers(submission_tag_writer, worker_state)

    def mount(self) -> None:
        """把服务交给路由表。路由只认识这里给它的那几样；换掉某个服务以后要重新挂一次。"""
        workspace = TeacherWorkspaceService(
            store=self.store,
            class_rosters=self.class_rosters,
            playgrounds=self.playgrounds,
            lessons=self.lessons,
            learners=self.learners,
            assignments=self.assignments,
            submissions=self.submissions,
            comments=self.comments,
            review_drafts=self.review_drafts,
            ai_access=self.ai_access,
            course_agent=self.ai_services.course_agent,
        )
        self.routers = (
            build_session_router(
                session_registry=self.session_registry,
                principal_accounts=self.principal_accounts,
                login_limiter=self.login_limiter,
                replica_token=self.replica_token,
                secure_cookies=self.secure_cookies,
            ),
            build_ai_router(
                ai_access=self.ai_access,
                services=self.ai_services,
                assignments=self.assignments,
                learners=self.learners,
                lessons=self.lessons,
            ),
            build_student_router(
                store=self.store,
                playgrounds=self.playgrounds,
                lessons=self.lessons,
                submissions=self.submissions,
                comments=self.comments,
                log_authorization=self.log_authorization,
                client_log_limiter=self.client_log_limiter,
            ),
            *build_teacher_routers(workspace=workspace, live=self.live),
            build_live_router(self.live),
            *build_operator_routers(
                store=self.store,
                class_rosters=self.class_rosters,
                playgrounds=self.playgrounds,
                submissions=self.submissions,
                comments=self.comments,
            ),
            self.replica_router,
        )

    def _start_workers(
        self, submission_tag_writer: SubmissionTagWriter | None, worker_state: Path | None
    ) -> None:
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
        consumers: list[DraftRequestConsumer | SubmissionRequestConsumer] = [self.draft_consumer]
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
