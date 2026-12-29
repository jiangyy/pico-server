"""谁能用哪条路由：每一条注册了的路由都在这张表里，加一条路由就得先想好每种人得到什么。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from collections.abc import Mapping
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote

from picopg.replica import Position, ReplicatedRecord, record_id_of
from picopg.server.bootstrap.app import build_server
from picopg.server.domains.ai import AiAccess
from picopg.server.domains.auth.model import PrincipalAccount, PrincipalSession
from picopg.server.domains.drafts.protocol import decision_log_id, revision_log_id
from picopg.server.domains.live.broker import Seat
from tests.test_app import _package

CAPABILITIES = ("playgrounds", "drafts", "submissions", "analysis")
#: 只属于 ana 那个班的东西都带着它：别的班和没登录的人，回答里不能有。
PRIVATE = "ana-only"
#: 老师还没给学生看的：ana 自己也不能看到。
UNSHOWN = "not-yet-shown"

#: 每条路由依次由这些人来问；ana 的老师排最后，下课、撤下这些动作不会挡住前面的人。
CALLERS = ("nobody", "ben", "ben-teacher", "ana", "operator", "ana-teacher")
#: 同一行的状态码与 CALLERS 对应。行的顺序有意义：结束一节课、撤下一节课的放在用到它们的后面。
ROUTES: Mapping[str, tuple[int, int, int, int, int, int]] = {
    "POST /api/v1/session/device": (401, 401, 401, 401, 401, 401),
    "POST /api/v1/operator/session": (201, 201, 201, 201, 201, 201),
    "DELETE /api/v1/operator/session": (200, 200, 200, 200, 200, 200),
    "GET /api/v1/session": (401, 200, 200, 200, 401, 200),
    "POST /api/v1/session": (201, 201, 201, 201, 201, 201),
    "DELETE /api/v1/session": (200, 200, 200, 200, 200, 200),
    "POST /api/v1/ai/answer": (401, 403, 403, 400, 401, 400),
    "POST /api/v1/ai/turn": (401, 403, 403, 400, 401, 400),
    "POST /api/v1/ai/reply": (401, 403, 403, 410, 401, 410),
    "GET /api/v1/playgrounds/{playground_id}/versions/{version_id}/package": (401, 200, 403, 200, 200, 403),
    "GET /api/v1/catalog": (401, 200, 403, 200, 200, 403),
    "GET /api/v1/lessons": (401, 200, 403, 200, 401, 403),
    "GET /api/v1/submissions": (401, 200, 200, 200, 401, 200),
    "POST /api/v1/client-log": (401, 200, 200, 200, 401, 200),
    "GET /api/v1/teacher/students/{student_id}/activity": (401, 404, 404, 404, 401, 200),
    "GET /api/v1/teacher/classes": (401, 200, 200, 200, 401, 200),
    "GET /api/v1/teacher/courses": (401, 403, 200, 403, 401, 200),
    "GET /api/v1/teacher/assignments": (401, 200, 200, 200, 401, 200),
    "POST /api/v1/teacher/assignments": (401, 404, 404, 404, 401, 201),
    "POST /api/v1/teacher/assignments/{assignment_id}": (401, 404, 404, 404, 401, 200),
    "POST /api/v1/teacher/submissions/{record_id}/comments": (401, 404, 404, 404, 401, 201),
    "POST /api/v1/teacher/submissions/{record_id}/draft": (401, 404, 404, 404, 401, 403),
    "GET /api/v1/teacher/submissions": (401, 200, 200, 200, 401, 200),
    "GET /api/v1/teacher/submissions/{record_id}": (401, 404, 404, 404, 401, 200),
    "GET /api/v1/teacher/submissions/{record_id}/review": (401, 404, 404, 404, 401, 200),
    "POST /api/v1/teacher/submissions/{record_id}/review": (401, 404, 404, 404, 401, 200),
    "POST /api/v1/teacher/submissions/{record_id}/review/publish": (401, 404, 404, 404, 401, 201),
    "GET /api/v1/teacher/lessons/published": (401, 404, 200, 404, 401, 200),
    "GET /api/v1/teacher/lessons/published/{lesson_id}": (401, 404, 404, 404, 401, 200),
    "GET /api/v1/teacher/lessons/{run_id}/design": (401, 404, 404, 403, 401, 200),
    "GET /api/v1/teacher/lessons": (401, 200, 200, 200, 401, 200),
    "GET /api/v1/teacher/lessons/{run_id}/work/design": (401, 404, 404, 404, 401, 200),
    "GET /api/v1/teacher/lessons/{run_id}/work/{batch_id}/entries/{index}": (401, 404, 404, 404, 401, 200),
    "GET /api/v1/teacher/lessons/taught": (401, 200, 200, 200, 401, 200),
    "GET /api/v1/teacher/lessons/work": (401, 200, 200, 200, 401, 200),
    "POST /api/v1/teacher/lessons/{run_id}/resolve": (401, 404, 404, 403, 401, 200),
    "POST /api/v1/teacher/lessons/{run_id}/collect": (401, 404, 404, 403, 401, 200),
    "GET /api/v1/teacher/lessons/{run_id}/work": (401, 404, 404, 404, 401, 200),
    "GET /api/v1/teacher/lessons/{run_id}/examples": (401, 404, 404, 404, 401, 200),
    "POST /api/v1/teacher/lessons/{run_id}/examples": (401, 404, 404, 403, 401, 200),
    "POST /api/v1/live/{run_id}/view": (401, 404, 404, 403, 401, 200),
    "GET /api/v1/live/{run_id}/design": (401, 404, 404, 200, 401, 200),
    "POST /api/v1/live/{run_id}/hand": (401, 404, 404, 200, 401, 403),
    "POST /api/v1/live/{run_id}/report": (401, 404, 404, 409, 401, 403),
    "POST /api/v1/live/{run_id}/observe": (401, 404, 404, 403, 401, 200),
    "POST /api/v1/live/{run_id}/messages": (401, 404, 404, 403, 401, 403),
    "GET /api/v1/live/{run_id}/events": (401, 404, 404, 200, 401, 200),
    "GET /api/v1/live": (401, 200, 200, 200, 401, 200),
    "POST /api/v1/operator/classes/{class_id}": (401, 401, 401, 401, 201, 401),
    "POST /api/v1/playgrounds/{playground_id}/versions": (401, 401, 401, 401, 200, 401),
    "POST /api/v1/operator/submissions/{record_id}/comments": (401, 401, 401, 401, 201, 401),
    "GET /api/v1/operator/submissions": (401, 401, 401, 401, 200, 401),
    "GET /api/v1/operator/submissions/{record_id}": (401, 401, 401, 401, 200, 401),
    "POST /api/v1/operator/principals/{principal_id}/drafts/{draft_id}/comments": (401, 401, 401, 401, 201, 401),
    "GET /api/v1/replica/logs/{log_id}/head": (401, 403, 403, 200, 401, 403),
    "GET /api/v1/replica/logs/{log_id}/records": (401, 403, 403, 200, 401, 403),
    "POST /api/v1/replica/logs/{log_id}/records": (401, 403, 403, 200, 401, 403),
    "HEAD /api/v1/replica/logs/{log_id}/records/{record_id}": (401, 403, 403, 204, 401, 403),
    "GET /api/v1/replica/handshake": (200, 200, 200, 200, 200, 200),
    "GET /api/v1/replica/identity": (401, 200, 200, 200, 401, 200),
    "GET /api/v1/replica/events": (401, 200, 403, 200, 401, 403),
    "GET /healthz": (200, 200, 200, 200, 200, 200),
    "HEAD /healthz": (200, 200, 200, 200, 200, 200),
    "POST /api/v1/live/{run_id}/present": (401, 404, 404, 403, 401, 200),
    "POST /api/v1/teacher/lessons/{run_id}/end": (401, 404, 404, 404, 401, 200),
    "POST /api/v1/teacher/lessons/{run_id}/release": (401, 404, 404, 404, 401, 200),
    "GET /api/v1/live/released": (401, 200, 200, 200, 401, 200),
    "GET /api/v1/live/{run_id}/released": (401, 404, 404, 200, 401, 404),
    "DELETE /api/v1/teacher/lessons/published/{lesson_id}": (401, 404, 404, 404, 401, 200),
    "POST /api/v1/teacher/lessons/published": (401, 404, 201, 404, 401, 201),
    "POST /api/v1/teacher/lessons": (401, 404, 404, 404, 401, 201),
}


def _record(
    log_id: str, parent: Position | None, data: dict[str, object], requires: tuple[Position, ...] = ()
) -> ReplicatedRecord:
    return ReplicatedRecord(record_id_of(log_id, parent, requires, data), log_id, parent, requires, data)


class _Tags:
    def accepts(self, _playground_id: str) -> bool:
        return True

    def create(self, **_values: object) -> str:
        return "tag"


class School:
    """两个班、一台 Server；ana 班上每样东西都有一份，让每条路由都有真的可给。"""

    def __init__(self, root: Path) -> None:
        sessions = [
            PrincipalSession.create("ana", "web", "ana", {}, CAPABILITIES),
            PrincipalSession.create("ben", "web", "ben", {}, CAPABILITIES),
            PrincipalSession.create("ana-teacher", "web", "ana-teacher", {}, ()),
            PrincipalSession.create("ben-teacher", "web", "ben-teacher", {}, ()),
        ]
        account = PrincipalAccount.create("cleo", "cleo-code")
        self.server = build_server(
            root, port=0, token="operator", principal_sessions=sessions,
            principal_accounts=[account], submission_tag_writer=_Tags(), ai_access=AiAccess(("ana", "ana-teacher")),
        )
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        services = self.server.services
        services.class_rosters.replace("a", ["ana-teacher"], ["ana"])
        services.class_rosters.replace("b", ["ben-teacher"], ["ben"])

        self.package = _package("Lesson")
        version = services.playgrounds.publish("lesson", None, "application/zip", self.package).version_id
        services.playgrounds.publish("spare", None, "application/zip", self.package)
        self.revisions = revision_log_id("ana", "lesson", "web")
        first = _record(self.revisions, None, {
            "type": "draft.revised", "draftId": "lesson", "replicaId": "web", "source": PRIVATE, "base": None,
        })
        requests = "principal/ana/submission/web/requests"
        submission = _record(requests, None, {
            "type": "submission.requested", "submissionId": "s", "playgroundId": "lesson",
            "revision": first.position.to_value(),
        }, (first.position,))
        self.next = _record(self.revisions, first.position, {
            "type": "draft.revised", "draftId": "lesson", "replicaId": "web", "source": PRIVATE,
            "base": first.position.to_value(),
        })
        for record in (first, submission):
            assert services.log.append(record.log_id, None, (record,)).kind == "accepted"

        workspace = services.teacher_workspace()
        assignment = workspace.publish_assignment(
            "ana-teacher", {"classId": "a", "playgroundId": "lesson", "title": PRIVATE}
        )
        self.review = {"comments": [{"text": UNSHOWN}]}
        workspace.save_review_draft("ana-teacher", submission.id, self.review)

        live = services.live
        self.design = {
            "id": "les", "title": PRIVATE, "slides": [{
                "id": "p1", "notes": UNSHOWN, "writing": [{"object": "x", "beat": "b1", "code": UNSHOWN}],
                "beats": [{"id": "b1", "title": UNSHOWN, "changes": {}}],
            }],
        }
        published = live.publish("ana-teacher", {"design": self.design, "aids": [], "replaces": None})
        run = live.start("ana-teacher", {
            "classId": "a", "privateDesign": self.design, "aids": [], "published": True,
        })
        self.presenter = live.views.claim(run.run_id)
        live.views.write(run.run_id, self.presenter, 1, {"place": {"slide": "p1"}, "p1/x": PRIVATE})
        self.seat = Seat("ana", "web")
        batch = live.collections().save(run, "ana-teacher", {"slide": "p1", "missing": [], "results": [{
            "seat": self.seat.value(), "received": 0, "seq": 1, "states": {}, "version": "1",
            "scopes": {"e": PRIVATE}, "background": {},
        }]})
        self.lesson_version = published.version_id
        self.params = {
            "playground_id": "lesson", "version_id": version, "student_id": "ana", "principal_id": "ana",
            "draft_id": "lesson", "class_id": "a", "record_id": submission.id, "lesson_id": "les",
            "assignment_id": assignment["assignmentId"], "run_id": run.run_id, "batch_id": batch["id"],
            "index": "0", "log_id": self.revisions,
        }

    def registered(self) -> list[str]:
        return [
            f"{method} /{'/'.join(entry.pattern.segments)}"
            for router in self.server.routers for entry in router._entries for method in entry.methods
        ]

    def body(self, route: str) -> object:
        """每条路由一份规规矩矩的请求：被拒绝只会是因为人不对。"""
        comment = {"author": "op", "text": "x"}
        plain = {"id": "les", "title": "x", "slides": [{"id": "p1"}]}
        return {
            "POST /api/v1/session": {"accessCode": "cleo-code"},
            "POST /api/v1/operator/session": {"token": "operator"},
            "POST /api/v1/client-log": {"level": "error", "page": "/", "text": "x"},
            "POST /api/v1/ai/reply": {"key": "k", "reply": {}},
            "POST /api/v1/teacher/assignments": {"classId": "a", "playgroundId": "spare", "title": "x"},
            "POST /api/v1/teacher/assignments/{assignment_id}": {"instructions": "x"},
            "POST /api/v1/teacher/submissions/{record_id}/comments": {"text": "x"},
            "POST /api/v1/teacher/submissions/{record_id}/review": self.review,
            "POST /api/v1/teacher/lessons": {"classId": "a", "design": plain},
            "POST /api/v1/teacher/lessons/published": {"design": plain, "aids": [], "replaces": None},
            "DELETE /api/v1/teacher/lessons/published/{lesson_id}": {"versionId": self.lesson_version},
            "POST /api/v1/teacher/lessons/{run_id}/resolve": {"seat": self.seat.value(), "hand": "h"},
            "POST /api/v1/teacher/lessons/{run_id}/collect": {"all": True, "slide": "p1"},
            "POST /api/v1/teacher/lessons/{run_id}/examples": {"presenter": self.presenter, "frames": []},
            "POST /api/v1/teacher/lessons/{run_id}/release": {"replaces": None, "frames": [], "scopes": []},
            "POST /api/v1/live/{run_id}/view": {"presenter": self.presenter, "seq": 2, "parts": {}},
            "POST /api/v1/live/{run_id}/hand": {"hand": "h"},
            "POST /api/v1/live/{run_id}/messages": {"message": {}},
            "POST /api/v1/operator/classes/{class_id}": {"teachers": ["ana-teacher"], "students": ["ana"]},
            "POST /api/v1/playgrounds/{playground_id}/versions": self.package,
            "POST /api/v1/operator/submissions/{record_id}/comments": comment,
            "POST /api/v1/operator/principals/{principal_id}/drafts/{draft_id}/comments": comment,
            "POST /api/v1/replica/logs/{log_id}/records": {
                "expectedHead": self.next.parent.to_value(), "records": [self.next.to_value()],
            },
        }.get(route, {})

    def ask(self, route: str, caller: str) -> tuple[int, str]:
        method, template = route.split(" ")
        params = dict(self.params)
        if route == "GET /api/v1/replica/logs/{log_id}/records":
            # 自己的修订只写不读；能读的是 Server 写的裁决。
            params["log_id"] = decision_log_id("ana", "lesson")
        if route.startswith("HEAD /api/v1/replica/"):
            params["record_id"] = self.next.parent.record_id
        path = template.format_map({name: quote(value, safe="") for name, value in params.items()})
        headers = {} if caller == "nobody" else {"Authorization": f"Bearer {caller}"}
        body = None
        if method in ("POST", "DELETE"):
            value = self.body(route)
            binary = isinstance(value, bytes)
            body = value if binary else json.dumps(value).encode()
            headers["Content-Type"] = "application/zip" if binary else "application/json"
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            # 事件流不会自己结束：连上了就够了。
            stream = response.getheader("Content-Type") == "text/event-stream"
            return response.status, "" if stream else response.read().decode("utf-8", "replace")
        finally:
            connection.close()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


class RouteAccessTest(unittest.TestCase):
    def test_every_route_answers_each_kind_of_caller_as_the_table_says(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            school = School(Path(temporary))
            try:
                self.assertEqual(sorted(school.registered()), sorted(ROUTES), "classify every route in ROUTES")
                wrong = []
                for route, expected in ROUTES.items():
                    for caller, status in zip(CALLERS, expected, strict=True):
                        answered, text = school.ask(route, caller)
                        if answered != status or answered >= 500:
                            wrong.append(f"{route} as {caller}: {answered}, not {status} {text[:120]}")
                        if PRIVATE in text and caller not in ("ana", "ana-teacher", "operator"):
                            wrong.append(f"{route} shows ana's work to {caller}")
                        if UNSHOWN in text and caller not in ("ana-teacher", "operator"):
                            wrong.append(f"{route} shows the teacher's notes to {caller}")
                self.assertEqual(wrong, [])
            finally:
                school.close()


if __name__ == "__main__":
    unittest.main()
