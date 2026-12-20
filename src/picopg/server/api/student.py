"""Student & shared client routes: catalog, package download, lesson search, submission history, and client logs."""

from __future__ import annotations

from collections.abc import Mapping

from picopg.replica import ReplicaLogStore
from picopg.server.application.student_submissions import history_value
from picopg.server.domains.auth.model import LogAuthorization
from picopg.server.domains.content.lessons import LessonIndex
from picopg.server.domains.content.releases import (
    PLAYGROUND_RELEASES_LOG_ID,
    PlaygroundPublisher,
)
from picopg.server.domains.review.comments import CommentError, CommentPublisher
from picopg.server.domains.submissions.protocol import SubmissionError
from picopg.server.domains.submissions.reader import SubmissionReader
from picopg.server.domains.telemetry.client_log import (
    ClientLogLimiter,
    client_logger,
    parse_client_log_entry,
)
from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.errors import HttpError
from picopg.server.platform.http.guards import require_authenticated
from picopg.server.platform.http.router import Router
from picopg.server.platform.persistence.packages import PackageError, PackageNotFound


def build_student_router(
    *,
    store: ReplicaLogStore,
    playgrounds: PlaygroundPublisher,
    lessons: LessonIndex,
    submissions: SubmissionReader,
    comments: CommentPublisher,
    log_authorization: LogAuthorization | None,
    client_log_limiter: ClientLogLimiter,
) -> Router:
    router = Router(
        error_map={
            PackageNotFound: (404, "package.not_found"),
            PackageError: (400, "package.invalid"),
            CommentError: (400, "submission.invalid"),
            SubmissionError: (400, "submission.invalid"),
        }
    )

    def require_catalog(req: HttpExchange) -> None:
        """能同步课程目录的人才能读目录、下载课程包和搜课程。"""
        identity = require_authenticated(req)
        if (
            log_authorization is None
            or log_authorization.access(identity, PLAYGROUND_RELEASES_LOG_ID) != "read"
        ):
            raise HttpError(403, "catalog.forbidden", "this account cannot read the catalog")

    def get_catalog(req: HttpExchange, _params: Mapping[str, str]) -> None:
        if not req.operator_authorized():
            require_catalog(req)
        releases = [release.to_catalog_value() for release in playgrounds.catalog()]
        req.send_json(200, {"playgrounds": releases})

    def get_package(req: HttpExchange, params: Mapping[str, str]) -> None:
        if not req.operator_authorized():
            require_catalog(req)
        version_id = params["version_id"]
        media_type, payload = playgrounds.package(params["playground_id"], version_id)
        req.send_bytes(200, payload, media_type, (("ETag", f'"{version_id}"'),))

    def search_lessons(req: HttpExchange, _params: Mapping[str, str]) -> None:
        require_catalog(req)
        text = req.query_first("q")
        if len(text) > 200:
            raise HttpError(400, "lessons.query.invalid", "query is too long")
        try:
            limit = int(req.query_first("limit", "5"))
        except ValueError:
            limit = 5
        req.send_no_store_json(200, {"results": lessons.search(text, limit)})

    def list_my_submissions(req: HttpExchange, _params: Mapping[str, str]) -> None:
        identity = require_authenticated(req)
        payload = history_value(submissions, comments, identity.principal_id, store=store)
        req.send_no_store_json(200, payload)

    def post_client_log(req: HttpExchange, _params: Mapping[str, str]) -> None:
        identity = require_authenticated(req)
        try:
            level, page, text = parse_client_log_entry(req.read_json())
        except ValueError as error:
            raise HttpError(400, "client_log.invalid", str(error)) from error
        if not client_log_limiter.allow(f"{identity.principal_id}/{identity.replica_id}"):
            raise HttpError(429, "client_log.limited", "too many client log entries")
        client_logger.warning(
            "[%s] %s/%s %s\n%s",
            level,
            identity.principal_id,
            identity.replica_id,
            page,
            text,
        )
        req.send_no_store_json(200, {"logged": True})

    router.get("/api/v1/catalog", get_catalog)
    router.get("/api/v1/playgrounds/{playground_id}/versions/{version_id}/package", get_package)
    router.get("/api/v1/lessons", search_lessons)
    router.get("/api/v1/submissions", list_my_submissions)
    router.post("/api/v1/client-log", post_client_log)
    return router
