"""Operator administration routes: class rosters, course packages, submissions, and review comments."""

from __future__ import annotations

from collections.abc import Mapping

from picopg.replica import InvalidReplicaData, ReplicaLogStore
from picopg.server.application.student_submissions import detail_value
from picopg.server.domains.classroom.roster import ClassRosterError, ClassRosterRepository
from picopg.server.domains.content.releases import PlaygroundPublisher
from picopg.server.domains.review.comments import CommentError, CommentPublisher
from picopg.server.domains.submissions.protocol import SubmissionError
from picopg.server.domains.submissions.reader import SubmissionNotFound, SubmissionReader
from picopg.server.domains.submissions.views import summary_value
from picopg.server.platform.http.context import HttpExchange
from picopg.server.platform.http.guards import require_operator
from picopg.server.platform.http.router import Router
from picopg.server.platform.persistence.packages import PackageError

Params = Mapping[str, str]


def build_operator_routers(
    *,
    store: ReplicaLogStore,
    class_rosters: ClassRosterRepository,
    playgrounds: PlaygroundPublisher,
    submissions: SubmissionReader,
    comments: CommentPublisher,
) -> tuple[Router, ...]:
    return (
        _class_router(class_rosters),
        _package_router(playgrounds),
        _submission_router(store, submissions, comments),
        _draft_comment_router(comments),
    )


def _class_router(class_rosters: ClassRosterRepository) -> Router:
    router = Router(
        before=require_operator,
        error_map={
            ClassRosterError: (400, "class.invalid"),
            InvalidReplicaData: (400, "class.invalid"),
        },
    )

    def replace_roster(req: HttpExchange, params: Params) -> None:
        body = req.read_json()
        if not isinstance(body, dict) or set(body) != {"teachers", "students"}:
            raise ClassRosterError("body must contain teachers and students")
        position = class_rosters.replace(params["class_id"], body["teachers"], body["students"])
        req.send_json(201, {"position": position.to_value()})

    router.post("/api/v1/operator/classes/{class_id}", replace_roster)
    return router


def _package_router(playgrounds: PlaygroundPublisher) -> Router:
    router = Router(
        before=require_operator,
        error_map={
            PackageError: (400, "package.invalid"),
            InvalidReplicaData: (400, "package.invalid"),
        },
    )

    def publish(req: HttpExchange, params: Params) -> None:
        result = playgrounds.publish(
            params["playground_id"],
            req.headers.get("X-Base-Version-Id"),
            req.headers.get_content_type(),
            req.read_bytes(playgrounds.max_package_bytes, too_large="package.too_large"),
        )
        status = {"conflict": 409, "accepted": 201}.get(result.status, 200)
        req.send_json(status, {"status": result.status, "version_id": result.version_id})

    router.post("/api/v1/playgrounds/{playground_id}/versions", publish)
    return router


def _submission_router(
    store: ReplicaLogStore, submissions: SubmissionReader, comments: CommentPublisher
) -> Router:
    router = Router(
        before=require_operator,
        error_map={
            CommentError: (400, "submission.invalid"),
            SubmissionError: (400, "submission.invalid"),
            InvalidReplicaData: (400, "submission.invalid"),
            SubmissionNotFound: (404, "submission.not_found"),
        },
    )

    def list_all(req: HttpExchange, _params: Params) -> None:
        items = [summary_value(item) for item in submissions.list()]
        req.send_no_store_json(200, {"submissions": items})

    def get_one(req: HttpExchange, params: Params) -> None:
        submission = submissions.get(params["record_id"])
        req.send_no_store_json(200, detail_value(store, comments, submission))

    def add_comment(req: HttpExchange, params: Params) -> None:
        author, text = _comment_body(req)
        submission = submissions.get(params["record_id"])
        position = comments.add_submission(
            submission.principal_id,
            submission.playground_id,
            author,
            text,
            submission.submission_id,
            submission.request,
            submission.revision,
        )
        req.send_json(201, {"position": position.to_value()})

    router.get("/api/v1/operator/submissions", list_all)
    router.get("/api/v1/operator/submissions/{record_id}", get_one)
    router.post("/api/v1/operator/submissions/{record_id}/comments", add_comment)
    return router


def _draft_comment_router(comments: CommentPublisher) -> Router:
    router = Router(
        before=require_operator,
        error_map={
            CommentError: (400, "comment.invalid"),
            InvalidReplicaData: (400, "comment.invalid"),
        },
    )

    def add_comment(req: HttpExchange, params: Params) -> None:
        author, text = _comment_body(req)
        position = comments.add(params["principal_id"], params["draft_id"], author, text)
        req.send_json(201, {"position": position.to_value()})

    router.post(
        "/api/v1/operator/principals/{principal_id}/drafts/{draft_id}/comments", add_comment
    )
    return router


def _comment_body(req: HttpExchange) -> tuple[str, str]:
    body = req.read_json()
    if not isinstance(body, dict) or set(body) != {"author", "text"}:
        raise CommentError("comment body must contain author and text")
    return body["author"], body["text"]
