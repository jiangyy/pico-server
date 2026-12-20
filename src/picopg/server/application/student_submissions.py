"""Cross-domain read models joining Submission facts with Review comments."""

from __future__ import annotations

from picopg.replica import ReplicaLogStore
from picopg.server.domains.review.comments import CommentPublisher
from picopg.server.domains.submissions.protocol import SubmissionError, read_source
from picopg.server.domains.submissions.reader import Submission, SubmissionReader, distinct
from picopg.server.domains.submissions.views import receipt_value, summary_value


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
        for comment in comments.comments(submission.principal_id, submission.playground_id)
        if comment.submission_request == submission.request
    ]
    return value


def history_value(
    submissions: SubmissionReader,
    comments: CommentPublisher,
    principal_id: str,
    store: ReplicaLogStore | None = None,
) -> dict[str, object]:
    comments_by_draft = {}
    values = []
    for submission in distinct(submissions.list_for(principal_id)):
        draft_comments = comments_by_draft.setdefault(
            submission.playground_id,
            comments.comments(submission.principal_id, submission.playground_id),
        )
        value: dict[str, object] = {
            "id": submission.request.record_id,
            "submissionId": submission.submission_id,
            "playgroundId": submission.playground_id,
            "status": submission.status,
            "comments": [
                comment.review_value()
                for comment in draft_comments
                if comment.submission_request == submission.request
            ],
        }
        if submission.submitted_at is not None:
            value["submittedAt"] = submission.submitted_at
        if submission.tag is not None:
            value["tag"] = submission.tag
        if submission.message is not None:
            value["message"] = submission.message
        if store is not None:
            try:
                value["source"] = read_source(store, submission)
            except SubmissionError:
                pass
        value.update(receipt_value(submission))
        values.append(value)
    return {"submissions": values}
