"""Submission validation keeps the submitted source in its owning draft."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from picopg.server.platform.persistence.writer import LogWriter
from picopg.replica import ReplicatedRecord, record_id_of
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.domains.drafts.protocol import revision_log_id
from picopg.server.application.student_submissions import history_value
from picopg.server.domains.review.comments import CommentPublisher
from picopg.server.domains.submissions.reader import SubmissionReader
from picopg.server.domains.submissions.worker import SubmissionRequestConsumer


def append(store, log_id, data, requires=()):
    parent = store.head(log_id)
    record = ReplicatedRecord(
        record_id_of(log_id, parent, requires, data), log_id, parent, requires, data
    )
    assert store.append(log_id, parent, (record,)).kind == "accepted"
    return record


class Tags:
    def __init__(self):
        self.sources = []

    def create(self, **values):
        self.sources.append(values["source"])
        return "submission/test"


class SubmissionValidationTest(unittest.TestCase):
    def check_submission(self, principal, draft, accepted):
        with tempfile.TemporaryDirectory() as directory:
            store = FileReplicaLogStore(Path(directory))
            revision = append(store, revision_log_id(principal, draft, "B"), {
                "type": "draft.revised", "draftId": draft, "replicaId": "B",
                "source": "print('submitted')", "base": None,
            })
            request = append(store, "principal/student/submission/A/requests", {
                "type": "submission.requested", "submissionId": "one",
                "playgroundId": "lesson", "revision": revision.position.to_value(),
            }, (revision.position,))
            tags = Tags()
            consumer = SubmissionRequestConsumer(LogWriter(store), (request.log_id,), tags)
            self.assertEqual(consumer.run_once(), 1)
            result = store.read("principal/student/submission/A/results", None, 10).records[0]
            self.assertEqual(
                result.data["type"],
                "submission.completed" if accepted else "submission.failed",
            )
            self.assertEqual(tags.sources, ["print('submitted')"] if accepted else [])

    def test_revision_from_another_draft_is_rejected(self):
        self.check_submission("student", "another-lesson", False)

    def test_another_student_is_rejected(self):
        self.check_submission("another-student", "lesson", False)

    def test_a_request_for_no_possible_playground_does_not_hide_the_students_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileReplicaLogStore(Path(directory))
            for draft in ("Not A Slug", "lesson"):
                revision = append(store, revision_log_id("student", draft, "A"), {
                    "type": "draft.revised", "draftId": draft, "replicaId": "A", "source": "1", "base": None,
                })
                append(store, "principal/student/submission/A/requests", {
                    "type": "submission.requested", "submissionId": draft,
                    "playgroundId": draft, "revision": revision.position.to_value(),
                }, (revision.position,))
            log = LogWriter(store)
            SubmissionRequestConsumer(log, ("principal/student/submission/A/requests",), Tags()).run_once()
            history = history_value(SubmissionReader(store), CommentPublisher(log), "student", store)
            self.assertEqual([(item["playgroundId"], item["status"]) for item in history["submissions"]], [("lesson", "completed")])

    def test_same_revision_from_another_device_is_valid(self):
        self.check_submission("student", "lesson", True)


if __name__ == "__main__":
    unittest.main()
