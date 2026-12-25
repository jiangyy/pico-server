"""Review drafts stay with the teacher until published, then the whole round reaches the student at once."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from picopg.server.bootstrap.app import PicoPGHttpServer
from picopg.server.domains.auth.model import AuthenticatedReplica, PrincipalSession
from picopg.server.domains.review.drafts import draft_log_id
from picopg.replica.file_store import FileReplicaLogStore
from tests.test_class_membership import _submission


def _call(base: str, path: str, token: str, method: str = "GET", value: object | None = None):
    body = None if value is None else json.dumps(value).encode()
    request = urllib.request.Request(base + path, method=method, data=body, headers={
        "Authorization": f"Bearer {token}", **({"Content-Type": "application/json"} if body else {}),
    })
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())


class ReviewDraftTest(unittest.TestCase):
    def test_a_draft_is_private_until_it_is_published_as_one_round(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = FileReplicaLogStore(root / "replica")
            request = _submission(store, "s1", "device")
            sessions = (
                PrincipalSession.create("t1", "web", "t1", {}, ()),
                PrincipalSession.create("t2", "web", "t2", {}, ()),
                PrincipalSession.create("s1", "device", "s1", {}, ("submissions",)),
            )
            server = PicoPGHttpServer(("127.0.0.1", 0), store, "op", root / "packages", principal_sessions=sessions)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base = f"http://{host}:{port}"
            path = f"/api/v1/teacher/submissions/{quote(request.id, safe='')}/review"
            anchor = {"from": {"line": 1, "column": 7}, "to": {"line": 1, "column": 11}, "quote": "'s1'"}
            try:
                self.assertEqual(_call(base, "/api/v1/operator/classes/c", "op", "POST", {"teachers": ["t1"], "students": ["s1"]})[0], 201)
                self.assertEqual(_call(base, path, "t1"), (200, {"draft": None}))
                self.assertEqual(_call(base, f"{path}/publish", "t1", "POST", {})[0], 400)
                comments = [{"text": "用变量名", "kind": "suggest", "anchor": anchor, "replacement": "name"}, {"text": "整体不错"}]
                status, saved = _call(base, path, "t1", "POST", {"comments": comments})
                self.assertEqual(status, 200, saved)
                self.assertEqual(saved["draft"]["comments"], comments)
                self.assertEqual(_call(base, path, "t1", "POST", {"comments": [{"text": "x", "kind": "scribble", "anchor": anchor}]})[0], 400)
                self.assertEqual(_call(base, path, "t2")[0], 404, "another teacher's class")

                # 草稿不进学生的同步日志，学生的提交历史里也还没有。
                self.assertIsNone(server.log_authorization.access(AuthenticatedReplica("s1", "device"), draft_log_id("t1", request.id)))
                [before] = _call(base, "/api/v1/submissions", "s1")[1]["submissions"]
                self.assertEqual(before["comments"], [])

                self.assertEqual(_call(base, f"{path}/publish", "t1", "POST", {}), (201, {"published": 2}))
                [after] = _call(base, "/api/v1/submissions", "s1")[1]["submissions"]
                self.assertEqual([item["text"] for item in after["comments"]], ["用变量名", "整体不错"])
                self.assertEqual(len({item["createdAt"] for item in after["comments"]}), 1, "one round, one moment")
                self.assertEqual(_call(base, path, "t1"), (200, {"draft": None}), "publishing clears the draft")

                # 公开以后、清掉草稿之前断了：老师再公开一次，学生不会看到两遍；这时新写的草稿也不被清掉。
                workspace, drafts = server.services.teacher_workspace(), server.services.review_drafts
                first = drafts.save("t1", request.id, [{"text": "第二轮"}])
                clear, drafts.clear = drafts.clear, lambda *_args: None  # type: ignore[method-assign]
                self.assertEqual(workspace.publish_review_draft("t1", request.id), 1)
                drafts.clear = clear  # type: ignore[method-assign]
                self.assertEqual(workspace.publish_review_draft("t1", request.id), 1)
                [after] = _call(base, "/api/v1/submissions", "s1")[1]["submissions"]
                self.assertEqual([item["text"] for item in after["comments"]], ["用变量名", "整体不错", "第二轮"])
                drafts.save("t1", request.id, [{"text": "第三轮"}])
                drafts.clear("t1", request.id, first)
                self.assertEqual(_call(base, path, "t1")[1]["draft"]["comments"], [{"text": "第三轮"}])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
