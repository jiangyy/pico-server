"""Live lessons: open, join, relay both ways, presence, and ending closes every stream."""

from __future__ import annotations

import json
import queue
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from picopg.server.app import PicoPGHttpServer
from picopg.server.live import http as live_http
from picopg.server.auth.model import PrincipalSession
from picopg.server.live.service import LiveService
from picopg.server.playgrounds.releases import PlaygroundRelease
from picopg.replica.file_store import FileReplicaLogStore

RELEASES = (PlaygroundRelease("hanoi", "v1", "application/zip", "汉诺塔"),)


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


class _Stream:
    """一路事件流：后台线程逐行读，每条 data 解成 JSON 放进队列；流结束放 None。"""

    def __init__(self, base: str, path: str, token: str) -> None:
        self.events: queue.Queue[object] = queue.Queue()
        request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}"})
        self.response = urllib.request.urlopen(request, timeout=5)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self) -> None:
        try:
            for raw in self.response:
                line = raw.decode().strip()
                if line.startswith("data: "):
                    self.events.put(json.loads(line[6:]))
        except OSError:
            pass
        self.events.put(None)

    def next(self) -> object:
        return self.events.get(timeout=3)

    def close(self) -> None:
        self.response.close()


class LiveLessonTest(unittest.TestCase):
    def setUp(self) -> None:
        # 断开的连接在写心跳时才发现：测试里把心跳调快，在线变化马上就到。
        self.heartbeat = live_http.HEARTBEAT_SECONDS
        live_http.HEARTBEAT_SECONDS = 0.1

    def tearDown(self) -> None:
        live_http.HEARTBEAT_SECONDS = self.heartbeat

    def test_a_lesson_relays_between_the_teacher_and_each_seat(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = FileReplicaLogStore(root / "replica")
            sessions = (
                PrincipalSession.create("t1", "web", "t1", {}, ()),
                PrincipalSession.create("t2", "web", "t2", {}, ()),
                PrincipalSession.create("s1", "laptop", "s1", {}, ("submissions",)),
                PrincipalSession.create("s2", "phone", "s2", {}, ("submissions",)),
            )
            server = PicoPGHttpServer(("127.0.0.1", 0), store, "op", root / "packages", principal_sessions=sessions)
            live = server.live
            server.live = LiveService(live.runs, live.broker, server.class_rosters.directory, lambda: RELEASES)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base = f"http://{host}:{port}"
            streams: list[_Stream] = []
            try:
                self.assertEqual(_call(base, "/api/v1/operator/classes/c1", "op", "POST",
                                       {"teachers": ["t1"], "students": ["s1"]})[0], 201)
                self.assertEqual(_call(base, "/api/v1/teacher/lessons", "t2", "POST",
                                       {"classId": "c1", "playgroundId": "hanoi"})[0], 404)
                self.assertEqual(_call(base, "/api/v1/teacher/lessons", "t1", "POST",
                                       {"classId": "c1", "playgroundId": "maze"})[0], 400)
                self.assertEqual(_call(base, "/api/v1/teacher/lessons", "t1", "POST",
                                       {"classId": "c1", "playgroundId": "hanoi", "versionId": "v0"})[0], 400)
                status, opened = _call(base, "/api/v1/teacher/lessons", "t1", "POST",
                                       {"classId": "c1", "playgroundId": "hanoi", "versionId": "v1"})
                self.assertEqual(status, 201, opened)
                self.assertEqual(opened["lesson"]["versionId"], "v1")
                run = opened["lesson"]["runId"]
                self.assertEqual([(item["runId"], item["versionId"]) for item in _call(base, "/api/v1/live", "s1")[1]["lessons"]], [(run, "v1")])
                self.assertEqual(_call(base, "/api/v1/live", "s2")[1], {"lessons": []})
                self.assertEqual(_call(base, f"/api/v1/live/{run}/events", "s2")[0], 404)

                teacher = _Stream(base, f"/api/v1/live/{run}/events", "t1")
                streams.append(teacher)
                student = _Stream(base, f"/api/v1/live/{run}/events", "s1")
                streams.append(student)
                seat = {"principalId": "s1", "replicaId": "laptop"}
                self.assertEqual(teacher.next(), {"presence": {**seat, "online": True}})
                self.assertEqual(_call(base, "/api/v1/teacher/lessons", "t1")[1]["lessons"][0]["seats"], [seat])
                late = _Stream(base, f"/api/v1/live/{run}/events", "t1")
                streams.append(late)
                self.assertEqual(late.next(), {"presence": {**seat, "online": True}}, "a teacher who connects later sees who is here")
                late.close()

                state = {"kind": "state", "state": {"seq": 1, "segments": {"freeze": {"hold": ["navigate"]}}}}
                self.assertEqual(_call(base, f"/api/v1/live/{run}/messages", "t1", "POST", {"to": seat, "message": state}),
                                 (202, {"delivered": True}))
                self.assertEqual(student.next(), {"message": state})
                self.assertEqual(_call(base, f"/api/v1/live/{run}/messages", "t1", "POST",
                                       {"to": {"principalId": "s1", "replicaId": "other"}, "message": state}),
                                 (202, {"delivered": False}))
                applied = {"kind": "applied", "seq": 1}
                self.assertEqual(_call(base, f"/api/v1/live/{run}/messages", "s1", "POST", {"message": applied})[0], 202)
                self.assertEqual(teacher.next(), {"from": seat, "message": applied})
                self.assertEqual(_call(base, f"/api/v1/live/{run}/messages", "s1", "POST", {"to": seat, "message": applied})[0], 400)
                self.assertEqual(_call(base, f"/api/v1/live/{run}/messages", "s1", "POST",
                                       {"message": {"kind": "facts", "code": "x" * 70_000}})[0], 413)

                student.close()
                self.assertEqual(teacher.next(), {"presence": {**seat, "online": False}})
                again = _Stream(base, f"/api/v1/live/{run}/events", "s1")
                streams.append(again)
                self.assertEqual(teacher.next(), {"presence": {**seat, "online": True}})

                self.assertEqual(_call(base, f"/api/v1/teacher/lessons/{run}/end", "t1", "POST", {})[0], 200)
                self.assertEqual(again.next(), {"ended": True})
                self.assertIsNone(again.next())
                self.assertEqual(teacher.next(), {"ended": True})
                self.assertEqual(_call(base, "/api/v1/live", "s1")[1], {"lessons": []})
            finally:
                for stream in streams:
                    stream.close()
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_opening_a_new_lesson_ends_the_class_lessons_still_open(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = FileReplicaLogStore(root / "replica")
            sessions = (PrincipalSession.create("t1", "web", "t1", {}, ()), PrincipalSession.create("s1", "d", "s1", {}, ()))
            server = PicoPGHttpServer(("127.0.0.1", 0), store, "op", root / "packages", principal_sessions=sessions)
            try:
                server.class_rosters.replace("c1", ["t1"], ["s1"])
                service = LiveService(server.live.runs, server.live.broker, server.class_rosters.directory, lambda: RELEASES)
                first = service.start("t1", {"classId": "c1", "playgroundId": "hanoi"})
                second = service.start("t1", {"classId": "c1", "playgroundId": "hanoi"})
                self.assertEqual(second.version_id, "v1")
                self.assertEqual([run.run_id for run in service.of_teacher("t1")], [second.run_id])
                self.assertIsNotNone(server.live.runs.get(first.run_id).ended_at)
                reads = 0
                real_read = store.read

                def counted(log_id, after, limit):
                    nonlocal reads
                    page = real_read(log_id, after, limit)
                    if log_id.endswith("/lessons") and page.records:
                        reads += len(page.records)
                    return page

                store.read = counted  # type: ignore[method-assign]
                self.assertEqual([run.run_id for run in service.of_student("s1")], [second.run_id])
                self.assertEqual([run.run_id for run in service.of_student("s1")], [second.run_id])
                self.assertEqual(reads, 0, "polling active lessons reuses the caught-up view instead of replaying logs")
            finally:
                server.server_close()


if __name__ == "__main__":
    unittest.main()
