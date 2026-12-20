


"""Student projection over every Submission owned by one Principal."""

from __future__ import annotations

import unittest
import json
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path


from picopg.server.bootstrap.app import PicoPGHttpServer
from picopg.server.domains.auth.model import PrincipalSession
from picopg.server.domains.drafts.protocol import revision_log_id
from picopg.server.domains.submissions.logs import result_log
from picopg.replica import ReplicatedRecord, record_id_of
from picopg.replica.file_store import FileReplicaLogStore


def _record(log_id, parent, requires, data):
    return ReplicatedRecord(
        record_id_of(log_id, parent, requires, data), log_id, parent, requires, data
    )


def _submission(store, principal_id: str, replica_id: str, submission_id: str):
    revision_log = revision_log_id(principal_id, "lesson", replica_id)
    revision = _record(revision_log, None, (), {
        "type": "draft.revised",
        "draftId": "lesson",
        "replicaId": replica_id,
        "source": f"print({replica_id!r})\n",
        "base": None,
    })
    assert store.append(revision_log, None, (revision,)).kind == "accepted"

    request_log = f"principal/{principal_id}/submission/{replica_id}/requests"
    request = _record(request_log, None, (revision.position,), {
        "type": "submission.requested",
        "submissionId": submission_id,
        "playgroundId": "lesson",
        "revision": revision.position.to_value(),
    })
    assert store.append(request_log, None, (request,)).kind == "accepted"

    response_log = result_log(request_log)
    response = _record(response_log, None, (request.position, revision.position), {
        "type": "submission.completed",
        "submissionId": submission_id,
        "playgroundId": "lesson",
        "request": request.position.to_value(),
        "revision": revision.position.to_value(),
        "tag": f"picopg/submissions/{submission_id}",
    })
    assert store.append(response_log, None, (response,)).kind == "accepted"
    return request, revision


def _get(base_url: str, token: str) -> tuple[int, object]:
    request = urllib.request.Request(
        f"{base_url}/api/v1/submissions",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


def _invalid_submission(store, principal_id: str, replica_id: str):
    request_log = f"principal/{principal_id}/submission/{replica_id}/requests"
    request = _record(request_log, None, (), {"type": "not-a-submission"})
    assert store.append(request_log, None, (request,)).kind == "accepted"


class StudentSubmissionsTest(unittest.TestCase):
    def test_student_submissions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = FileReplicaLogStore(root / "replica")
            first, first_revision = _submission(store, "student", "A", "submission-a")
            _submission(store, "student", "B", "submission-b")
            _submission(store, "other", "C", "submission-c")
            _invalid_submission(store, "other", "D")
            _invalid_submission(store, "broken", "E")
            sessions = (
                PrincipalSession.create(
                    "student", "A", "student-token", {}, ["submissions"]
                ),
                PrincipalSession.create(
                    "broken", "E", "broken-token", {}, ["submissions"]
                ),
            )
            server = PicoPGHttpServer(
                ("127.0.0.1", 0),
                store,
                "operator-token",
                root / "packages",
                principal_sessions=sessions,
            )
            server.services.comments.add_submission(
                "student",
                "lesson",
                "teacher",
                "Only the first Submission.",
                "submission-a",
                first.position,
                first_revision.position,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base_url = f"http://{host}:{port}"
            try:
                status, payload = _get(base_url, "student-token")
                assert status == 200
                submissions = payload["submissions"]  # type: ignore[index]
                assert [item["submissionId"] for item in submissions] == [
                    "submission-a",
                    "submission-b",
                ]
                assert [item["source"] for item in submissions] == [
                    "print('A')\n",
                    "print('B')\n",
                ]
                [comment] = submissions[0]["comments"]
                assert {key: comment[key] for key in ("author", "text")} == {
                    "author": "teacher",
                    "text": "Only the first Submission.",
                }
                assert comment["createdAt"].endswith("Z"), "the comment carries the server time it was written"
                assert submissions[1]["comments"] == []
                assert all("replicaId" not in item for item in submissions)
                assert all(item["id"] for item in submissions)
                assert _get(base_url, "wrong")[0] == 401
                # 客户端写坏的请求是不可信输入：跳过它，学生其余的提交照常可见（日志不可删，报错就永远看不到了）。
                status, listed = _get(base_url, "broken-token")
                assert status == 200
                assert listed["submissions"] == []  # type: ignore[index]

                # 引用其他草稿修订的失败请求同样不破坏历史列表，只是省略 source。
                other_rev_log = revision_log_id("broken", "other", "E")
                other_rev = _record(other_rev_log, None, (), {
                    "type": "draft.revised",
                    "draftId": "other",
                    "replicaId": "E",
                    "source": "print('other')\n",
                    "base": None,
                })
                assert store.append(other_rev_log, None, (other_rev,)).kind == "accepted"
                bad_req_log = "principal/broken/submission/E/requests"
                head = store.head(bad_req_log)
                bad_req = _record(bad_req_log, head, (other_rev.position,), {
                    "type": "submission.requested",
                    "submissionId": "submission-bad-rev",
                    "playgroundId": "lesson",
                    "revision": other_rev.position.to_value(),
                })
                assert store.append(bad_req_log, head, (bad_req,)).kind == "accepted"
                status, listed_bad = _get(base_url, "broken-token")
                assert status == 200
                assert [item["submissionId"] for item in listed_bad["submissions"]] == ["submission-bad-rev"]  # type: ignore[index]
                assert "source" not in listed_bad["submissions"][0]  # type: ignore[index]
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
