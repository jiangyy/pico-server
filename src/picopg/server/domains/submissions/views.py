"""Pure Submission serialization projections (free of Review domain coupling)."""

from __future__ import annotations

from picopg.server.domains.submissions.reader import Submission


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
