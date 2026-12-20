"""Bad input is the client's error on every route: malformed bodies are 400, any credential that does not match is 401."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from picopg.server.domains.ai.prompt import AiServices
from picopg.server.domains.ai.access import AiAccess
from picopg.server.bootstrap.app import build_server
from picopg.server.domains.auth.model import PrincipalAccount


class FakeHint:
    def hint(self, *args):
        return {"text": "hint"}


class ErrorContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.server = build_server(
            Path(self.temporary.name), port=0, token="operator-secret", secure_cookies=False,
            principal_accounts=[
                PrincipalAccount.create("student", "code", ["playgrounds"]),
                PrincipalAccount.create("guest", "guest-code", []),
            ],
            ai_access=AiAccess(everyone=True), ai_services=AiServices(course_hint=FakeHint()),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temporary.cleanup()

    def call(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> int:
        return self.answer(method, path, body, headers)[0]

    def answer(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, str | None]:
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        try:
            # http.client 只收 latin-1 的头：非 ASCII 的值先按 UTF-8 编成字节，像浏览器那样原样发出。
            encoded = {name: value.encode("utf-8").decode("latin-1") for name, value in (headers or {}).items()}
            connection.request(method, path, body=body, headers=encoded)
            response = connection.getresponse()
            value = json.loads(response.read())
            return response.status, value.get("error", {}).get("code")
        finally:
            connection.close()

    def session(self, code: str = "code") -> str:
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        connection.request("POST", "/api/v1/session", body=json.dumps({"accessCode": code}), headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        response.read()
        connection.close()
        return "; ".join(value.split(";", 1)[0] for name, value in response.getheaders() if name.lower() == "set-cookie")

    def test_malformed_bodies_are_bad_requests_on_every_route(self) -> None:
        cookie = self.session()
        for path in ("/api/v1/ai/answer", "/api/v1/ai/turn", "/api/v1/ai/reply", "/api/v1/client-log", "/api/v1/session"):
            for body, content_type in ((b"{not json", "application/json"), (b"{}", "text/plain")):
                status = self.call("POST", path, body, {"Content-Type": content_type, "Cookie": cookie})
                assert status == 400, (path, content_type, status)

    def test_a_credential_with_non_ascii_characters_is_simply_wrong(self) -> None:
        json_header = {"Content-Type": "application/json"}
        assert self.call("POST", "/api/v1/session", json.dumps({"accessCode": "访问码"}).encode(), json_header) == 401
        assert self.call("POST", "/api/v1/operator/session", json.dumps({"token": "口令"}).encode(), json_header) == 401
        assert self.call("GET", "/api/v1/session", headers={"Authorization": "Bearer 令牌"}) == 401
        assert self.call("GET", "/api/v1/operator/submissions", headers={"Authorization": "Bearer 令牌"}) == 401
    def test_each_group_of_routes_names_a_malformed_body_its_own_way(self) -> None:
        student = {"Content-Type": "application/json", "Cookie": self.session()}
        operator = {"Content-Type": "application/json", "Authorization": "Bearer operator-secret"}
        for path, headers, code in (
            ("/api/v1/teacher/assignments", student, "request.invalid"),
            ("/api/v1/teacher/lessons", student, "request.invalid"),
            ("/api/v1/ai/answer", student, "ai.request.invalid"),
            ("/api/v1/session", student, "session.invalid"),
            ("/api/v1/operator/classes/c1", operator, "class.invalid"),
            ("/api/v1/operator/submissions/r/comments", operator, "submission.invalid"),
            ("/api/v1/operator/principals/p/drafts/d/comments", operator, "comment.invalid"),
            ("/api/v1/playgrounds/hanoi/versions", operator, "package.invalid"),
        ):
            assert self.answer("POST", path, b"{not json", headers) == (400, code), path

    def test_nobody_is_401_and_the_wrong_role_is_403(self) -> None:
        guest = {"Cookie": self.session("guest-code")}
        for path, code in (
            ("/api/v1/catalog", "catalog.forbidden"),
            ("/api/v1/lessons?q=x", "catalog.forbidden"),
            ("/api/v1/teacher/courses", "teacher.forbidden"),
        ):
            assert self.answer("GET", path) == (401, "auth.required"), path
            assert self.answer("GET", path, headers=guest) == (403, code), path

    def test_every_operator_route_is_behind_the_operator_credential(self) -> None:
        """运维接口都在 /api/v1/operator/ 下（发课包除外）：登录的学生也进不来，旧的地址不再有。"""
        student = {"Content-Type": "application/json", "Cookie": self.session()}
        for path in (
            "/api/v1/operator/classes/c1",
            "/api/v1/operator/submissions/r/comments",
            "/api/v1/operator/principals/p/drafts/d/comments",
            "/api/v1/playgrounds/hanoi/versions",
        ):
            assert self.answer("POST", path, b"{}", student) == (401, "auth.required"), path
        assert self.call("POST", "/api/v1/principals/p/drafts/d/comments", b"{}", student) == 404


if __name__ == "__main__":
    unittest.main()
