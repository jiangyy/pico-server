from __future__ import annotations

from picopg.server.review.comments import CommentPublisher
from picopg.server.submissions.reader import Submission
from picopg.server.submissions.protocol import read_source
from picopg.replica import ReplicaLogStore


def summary_value(submission: Submission) -> dict[str, object]:
    value: dict[str, object] = {
        "requestRecordId": submission.request.record_id,
        "principalId": submission.principal_id,
        "replicaId": submission.replica_id,
        "submissionId": submission.submission_id,
        "playgroundId": submission.playground_id,
        "revision": submission.revision.to_value(),
        "status": submission.status,
    }
    if submission.submitted_at is not None:
        value["submittedAt"] = submission.submitted_at
    if submission.tag is not None:
        value["tag"] = submission.tag
    if submission.message is not None:
        value["message"] = submission.message
    value.update(receipt_value(submission))
    return value


def receipt_value(submission: Submission) -> dict[str, object]:
    value: dict[str, object] = {}
    if submission.received_at is not None:
        value["receivedAt"] = submission.received_at
    if submission.assignment_id is not None:
        value["assignmentId"] = submission.assignment_id
        if submission.status == "completed":
            value["assignmentRevision"] = submission.assignment_revision
            value["late"] = submission.late
    if submission.code is not None:
        value["code"] = submission.code
    return value


def detail_value(
    store: ReplicaLogStore,
    comments: CommentPublisher,
    submission: Submission,
) -> dict[str, object]:
    source = read_source(store, submission)
    value = summary_value(submission)
    value["request"] = submission.request.to_value()
    value["source"] = source
    value["comments"] = [
        {"position": comment.position.to_value(), **comment.review_value()}
        for comment in comments.comments(
            submission.principal_id, submission.playground_id
        )
        if comment.submission_request == submission.request
    ]
    return value
