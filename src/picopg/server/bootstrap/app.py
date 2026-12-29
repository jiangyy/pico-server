"""Composition root: the services, the background workers that follow the Logs, and the routes that expose them."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from picopg.replica import ReplicaLogStore
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.api.ai import build_ai_router
from picopg.server.api.live import build_live_router
from picopg.server.api.operator import build_operator_routers
from picopg.server.api.session import build_session_router
from picopg.server.api.student import build_student_router
from picopg.server.api.teacher import build_teacher_routers
from picopg.server.bootstrap.http_server import LogBinding, ReplicaHttpServer
from picopg.server.bootstrap.services import Services, build_services
from picopg.server.domains.ai import AiAccess, AiServices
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
from picopg.server.domains.content.packages import PackageAdapter
from picopg.server.domains.content.releases import PLAYGROUND_RELEASES_LOG_ID, PlaygroundLogRule
from picopg.server.domains.drafts.protocol import DraftLogRule
from picopg.server.domains.drafts.worker import (
    DraftRequestConsumer,
    draft_request_logs,
    is_draft_request_log,
)
from picopg.server.domains.submissions.logs import (
    SubmissionLogRule,
    is_request_log,
    request_logs as submission_request_logs,
)
from picopg.server.domains.submissions.worker import (
    SubmissionRequestConsumer,
    SubmissionTagWriter,
)
from picopg.server.domains.telemetry.analysis import LearningAnalysisLogRule
from picopg.server.domains.telemetry.client_log import ClientLogLimiter
from picopg.server.platform.persistence.writer import LogWriter
from picopg.server.platform.workers import LogConsumer, ServerWorkerThread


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
        ai_services: AiServices | None = None,
        ai_access: AiAccess | None = None,
        login_limiter: LoginLimiter | None = None,
        client_log_limiter: ClientLogLimiter | None = None,
        worker_state: Path | None = None,
    ) -> None:
        self.workers: tuple[ServerWorkerThread, ...] = ()
        sessions = tuple(principal_sessions)
        accounts = tuple(principal_accounts)
        if accounts and session_registry is None:
            raise ValueError("principal accounts require a Session registry")
        authenticator, authorization = _authentication(sessions, accounts, session_registry)
        log = LogWriter(store)
        super().__init__(
            address,
            log,
            token,
            bindings=_with_releases(bindings, sessions),
            authenticator=authenticator,
            log_authorization=authorization,
            operator_authenticator=(
                session_registry.authenticate_operator if session_registry is not None else None
            ),
        )
        self._session_router = build_session_router(
            session_registry=session_registry,
            principal_accounts=accounts,
            login_limiter=login_limiter or LoginLimiter(),
            replica_token=token,
            secure_cookies=secure_cookies,
        )
        self._client_log_limiter = client_log_limiter or ClientLogLimiter()
        services = build_services(
            log,
            package_root,
            (principal.principal_id for principal in (*sessions, *accounts)),
            package_adapter=package_adapter,
            ai=ai_services,
            ai_access=ai_access,
            submittable=submission_tag_writer.accepts if submission_tag_writer else lambda _id: False,
        )
        self.mount(services)
        self.workers = _start_workers(
            log, self.bindings, services.assignments, submission_tag_writer, worker_state
        )

    @property
    def services(self) -> Services:
        """路由正在用的那一份；要换就 mount 另一份。"""
        return self._services

    def mount(self, services: Services) -> None:
        """把服务交给路由表。路由只认识这里给它的那几样。"""
        self._services = services
        store = services.log.store
        self.routers = (
            self._session_router,
            build_ai_router(
                ai_access=services.ai_access,
                services=services.ai,
                assignments=services.assignments,
                learners=services.learners,
                lessons=services.lessons,
            ),
            build_student_router(
                store=store,
                playgrounds=services.playgrounds,
                lessons=services.lessons,
                submissions=services.submissions,
                comments=services.comments,
                log_authorization=self.log_authorization,
                client_log_limiter=self._client_log_limiter,
            ),
            *build_teacher_routers(workspace=services.teacher_workspace(), live=services.live),
            build_live_router(services.live),
            *build_operator_routers(
                store=store,
                class_rosters=services.class_rosters,
                playgrounds=services.playgrounds,
                submissions=services.submissions,
                comments=services.comments,
            ),
            self.replica_router,
        )

    def server_close(self) -> None:
        for worker in self.workers:
            worker.close()
        super().server_close()


def _with_releases(
    bindings: Iterable[LogBinding] | None, sessions: tuple[PrincipalSession, ...]
) -> list[LogBinding]:
    """课程目录总是公开的，而且只有 Server 写它。"""
    if any(session.grants.get(PLAYGROUND_RELEASES_LOG_ID) == "append" for session in sessions):
        raise ValueError(f"{PLAYGROUND_RELEASES_LOG_ID!r} is server-owned and read-only")
    exposed = list(bindings or ())
    access = next((access for log_id, access in exposed if log_id == PLAYGROUND_RELEASES_LOG_ID), None)
    if access is None:
        exposed.append((PLAYGROUND_RELEASES_LOG_ID, "read"))
    elif access != "read":
        raise ValueError(f"{PLAYGROUND_RELEASES_LOG_ID!r} is server-owned and must be read-only")
    return exposed


def _authentication(
    sessions: tuple[PrincipalSession, ...],
    accounts: tuple[PrincipalAccount, ...],
    registry: FileSessionRegistry | None,
) -> tuple[CompositeAuthenticator | None, PrincipalLogAuthorization | None]:
    """配置里写死的会话和登录得来的会话一起认；两样都没有时只有 operator token。"""
    if not sessions and registry is None:
        return None, None
    registries = [] if registry is None else [registry]
    authenticators = ([StaticAuthenticator(sessions)] if sessions else []) + registries
    directories = ([StaticReplicaDirectory(sessions)] if sessions else []) + registries
    rules = (PlaygroundLogRule(), DraftLogRule(), SubmissionLogRule(), LearningAnalysisLogRule())
    return CompositeAuthenticator(authenticators), PrincipalLogAuthorization(
        sessions, CompositeReplicaDirectory(directories), accounts, rules
    )


def _start_workers(
    log: LogWriter,
    bindings: Mapping[str, str],
    assignments: AssignmentService,
    submission_tag_writer: SubmissionTagWriter | None,
    worker_state: Path | None,
) -> tuple[ServerWorkerThread, ...]:
    def known(configured: Iterable[str], belongs: Callable[[str], bool]) -> tuple[str, ...]:
        return tuple(sorted({*configured, *filter(belongs, log.store.log_ids())}))

    consumers: list[LogConsumer] = [
        DraftRequestConsumer(
            log,
            known(draft_request_logs(bindings), is_draft_request_log),
            None if worker_state is None else worker_state / "drafts.json",
        )
    ]
    if submission_tag_writer is not None:
        consumers.append(
            SubmissionRequestConsumer(
                log,
                known(submission_request_logs(bindings), is_request_log),
                submission_tag_writer,
                assignment=assignments.latest,
            )
        )
    # 草稿与提交各一个线程：提交要跑 git，不能让正在编辑的学生排在它后面。
    workers = tuple(ServerWorkerThread((consumer,)) for consumer in consumers)
    for worker in workers:
        log.subscribe(worker.log_appended)
        worker.start()
    return workers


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
    ai_services: AiServices | None = None,
    ai_access: AiAccess | None = None,
    login_limiter: LoginLimiter | None = None,
) -> PicoPGHttpServer:
    """The Server over one data directory."""
    return PicoPGHttpServer(
        (host, port),
        FileReplicaLogStore(data_dir / "replica"),
        token,
        data_dir / "packages",
        bindings=bindings,
        principal_sessions=principal_sessions or (),
        principal_accounts=principal_accounts or (),
        session_registry=FileSessionRegistry(data_dir / "auth" / "sessions.json"),
        secure_cookies=secure_cookies,
        submission_tag_writer=submission_tag_writer,
        ai_services=ai_services,
        ai_access=ai_access,
        login_limiter=login_limiter,
        worker_state=data_dir / "workers",
    )
