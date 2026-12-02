from __future__ import annotations

from picopg.replica import ReplicaLogStore
from picopg.server.review.comments import CommentPublisher
from picopg.server.submissions.protocol import SubmissionError, read_source
from picopg.server.submissions.reader import SubmissionReader, distinct
from picopg.server.submissions.views import receipt_value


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
        value = {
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
