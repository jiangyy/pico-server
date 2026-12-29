"""Live lessons: open, join, relay both ways, presence, and ending closes every stream."""

from __future__ import annotations

from dataclasses import replace
import json
import queue
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from picopg.server.bootstrap.app import PicoPGHttpServer
from picopg.server.api import live as live_api
from picopg.server.domains.auth.model import PrincipalSession
from picopg.server.domains.live.package import (
    PRIVATE_BEAT_FIELDS,
    PRIVATE_SLIDE_FIELDS,
    PUBLIC_BEAT_FIELDS,
    PUBLIC_SLIDE_FIELDS,
    public_design,
    read_package,
    read_public_package,
)
from picopg.server.domains.live.runs import LessonError
from picopg.server.domains.live.service import LiveService
from picopg.server.domains.content.releases import PlaygroundRelease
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

    def __init__(self, base: str, path: str, token: str, report: bool = False) -> None:
        self.events: queue.Queue[object] = queue.Queue()
        request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}", **({"X-Pico-Participation":"1"} if report else {})})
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
        self.heartbeat = live_api.HEARTBEAT_SECONDS
        live_api.HEARTBEAT_SECONDS = 0.1

    def tearDown(self) -> None:
        live_api.HEARTBEAT_SECONDS = self.heartbeat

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
            live = server.services.live
            live = LiveService(live.runs, live.broker, server.services.class_rosters.directory, lambda: RELEASES)
            server.mount(replace(server.services, live=live))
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
                server.services.class_rosters.replace("c1", ["t1"], ["s1"])
                service = LiveService(server.services.live.runs, server.services.live.broker, server.services.class_rosters.directory, lambda: RELEASES)
                first = service.start("t1", {"classId": "c1", "playgroundId": "hanoi"})
                second = service.start("t1", {"classId": "c1", "playgroundId": "hanoi"})
                self.assertEqual(second.version_id, "v1")
                self.assertEqual([run.run_id for run in service.of_teacher("t1")], [second.run_id])
                self.assertIsNotNone(server.services.live.runs.get(first.run_id).ended_at)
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


DESIGN = {"schemaVersion": 3, "id": "hanoi-eight", "title": "汉诺塔", "slides": [{"id": "tool", "title": "塔", "objects": [], "beats": []}]}

AID = {"type": "aid.0123456789abcdef01234567", "title": "面积", "description": "拖动边长", "model": {"fields": [], "source": "({})"}, "view": {"source": "({})"}}

#: 每个公开页字段都用上的一页。教具自己的设定也可以叫 notes、writing：那是公开的教具内容，不是页上的私有字段。
FULL = {"schemaVersion": 3, "id": "hanoi-eight", "title": "汉诺塔", "slides": [{
    "id": "tool", "title": "塔",
    "defaultPanels": ["code"], "capsuleActions": [{"unitId": "code", "id": "run"}, {"id": "next"}],
    "bindings": [{"source": "code", "event": "ran", "target": "tower", "action": "move", "args": {"from": {"from": "peg"}, "notes": {"value": 1}}}],
    "objects": [{"id": "code", "type": "pico.code", "version": 1, "name": "程序", "frame": {"x": 0, "y": 2.5, "w": 50, "h": 90},
                 "config": {"code": {"value": "print('<塔>')\n", "inClass": True}, "notes": {"value": "圈出这一行", "inClass": False}, "writing": {"value": True, "inClass": False}},
                 "appearance": {"size": "large"}}],
    "beats": [{"id": "second", "changes": {"code": {"shown": False, "values": {"code": "n = 3\n", "notes": "换成三层"}}}}],
}]}


class SharedLessonTest(unittest.TestCase):
    """全班看同一份 Lesson：同一版、只有老师能写、晚来和重连的拿到此刻的样子。"""

    def setUp(self) -> None:
        self.heartbeat = live_api.HEARTBEAT_SECONDS
        live_api.HEARTBEAT_SECONDS = 0.1
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        sessions = tuple(PrincipalSession.create(name, device, name, {}, ()) for name, device in (
            ("t1", "web"), ("t2", "web"), ("s1", "laptop"), ("s2", "phone"), ("s3", "pad"),
        ))
        self.server = PicoPGHttpServer(("127.0.0.1", 0), FileReplicaLogStore(root / "replica"), "op", root / "packages", principal_sessions=sessions)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"
        self.streams: list[_Stream] = []
        self.server.services.class_rosters.replace("c1", ["t1"], ["s1", "s2"])
        self.server.services.class_rosters.replace("c2", ["t2"], ["s3"])

    def tearDown(self) -> None:
        live_api.HEARTBEAT_SECONDS = self.heartbeat
        for stream in self.streams:
            stream.close()
        self.server.shutdown()
        self.server.server_close()

    def call(self, path: str, token: str, method: str = "GET", value: object | None = None):
        return _call(self.base, path, token, method, value)

    def open(self) -> str:
        status, body = self.call("/api/v1/teacher/lessons", "t1", "POST", {"classId": "c1", "design": DESIGN})
        self.assertEqual(status, 201, body)
        return body["lesson"]["runId"]

    def stream(self, run: str, token: str) -> _Stream:
        stream = _Stream(self.base, f"/api/v1/live/{run}/events", token)
        self.streams.append(stream)
        return stream

    def claim(self, run: str) -> dict:
        status, body = self.call(f"/api/v1/live/{run}/present", "t1", "POST", {})
        self.assertEqual(status, 200, body)
        return body

    def mark(self, run: str, version: int) -> str:
        return self.server.services.live.views.mark(run, version)

    def write(self, run: str, presenter: str, seq: int, parts: dict, token: str = "t1"):
        return self.call(f"/api/v1/live/{run}/view", token, "POST", {"presenter": presenter, "seq": seq, "parts": parts})

    def test_every_device_reads_the_version_the_class_started_with(self) -> None:
        run = self.open()
        [found] = self.call("/api/v1/live", "s1")[1]["lessons"]
        self.assertEqual((found["runId"], found["lesson"]["lessonId"], found["lesson"]["title"]), (run, "hanoi-eight", "汉诺塔"))
        self.assertTrue(found["lesson"]["versionId"].startswith("sha256:"))
        self.assertNotIn("playgroundId", found)
        for token in ("t1", "s1", "s2"):
            self.assertEqual(self.call(f"/api/v1/live/{run}/design", token), (200, DESIGN))
        self.assertEqual(self.call(f"/api/v1/live/{run}/design", "s3")[0], 404, "another class does not see it")
        self.assertEqual(self.call(f"/api/v1/live/{run}/design", "t2")[0], 404)

    def test_notes_and_malformed_designs_are_refused(self) -> None:
        for design in (
            {**DESIGN, "slides": [{**DESIGN["slides"][0], "notes": "别告诉学生"}]},
            {**DESIGN, "slides": []}, {**DESIGN, "id": "../x"}, {**DESIGN, "title": " "}, [],
        ):
            self.assertEqual(self.call("/api/v1/teacher/lessons", "t1", "POST", {"classId": "c1", "design": design})[0], 400, design)
        self.assertEqual(self.call("/api/v1/teacher/lessons", "t2", "POST", {"classId": "c1", "design": DESIGN})[0], 404)
        self.assertEqual(self.call("/api/v1/teacher/lessons", "s1", "POST", {"classId": "c1", "design": DESIGN})[0], 404)
        self.assertEqual(self.call("/api/v1/live", "s1")[1], {"lessons": []})

    def test_the_class_gets_only_the_public_slide_fields_and_the_teacher_gets_everything(self) -> None:
        root = "/api/v1/teacher/lessons"
        self.server.services.class_rosters.replace("c1", ["t1", "t2"], ["s1", "s2"])
        secret = {
            "notes": "SECRET-讲稿",
            "writing": [{"object": "code", "beat": None, "code": "SECRET-答案"}],
            "teacherHint": {"later": "SECRET-以后才有的字段"},
        }
        plain = {"id": "last", "title": "收尾", "objects": [], "beats": []}
        public = {**FULL, "slides": [*FULL["slides"], plain]}
        [beat] = FULL["slides"][0]["beats"]
        titled = {**beat, "title": "SECRET-改好了", "cue": "SECRET-以后才有的阶段字段"}
        private = {**public, "slides": [{**FULL["slides"][0], **secret, "beats": [titled]}, {**plain, "writing": []}]}
        package = {"design": private, "aids": [AID]}
        status, body = self.call(f"{root}/published", "t1", "POST", {**package, "replaces": None})
        self.assertEqual(status, 201, body)
        for published in (True, False):
            status, body = self.call(root, "t1", "POST", {
                "classId": "c1", "privateDesign": private, "aids": [AID], "published": published,
            })
            self.assertEqual(status, 201, body)
            run = body["lesson"]["runId"]
            shared = (200, {"design": public, "aids": [AID]})
            self.assertEqual(self.call(f"{root}/{run}/design", "t1"), (200, package))
            self.assertEqual(self.call(f"{root}/{run}/design", "t2"), shared, "a colleague reads the class's copy")
            for token in ("s1", "s2", "t1"):
                self.assertEqual(self.call(f"/api/v1/live/{run}/design", token), shared)
            self.assertEqual(self.call(f"{root}/{run}/end", "t1", "POST", {})[0], 200)
            self.assertEqual(self.call(f"{root}/{run}/work/design", "t1"), shared)
        self.assertEqual(self.call(f"{root}/published/hanoi-eight", "t1"), (200, package))

    def test_a_public_design_with_any_other_slide_field_is_refused(self) -> None:
        live = self.server.services.live
        for field in ("notes", "writing", "teacherHint"):
            for value in ("x", [], None):
                # 不在第一页也查得到。
                design = {**DESIGN, "slides": [*DESIGN["slides"], {**DESIGN["slides"][0], "id": "b", field: value}]}
                body = {"classId": "c1", "design": design}
                with self.subTest(field=field, value=value):
                    status, answer = self.call("/api/v1/teacher/lessons", "t1", "POST", body)
                    self.assertEqual((status, answer["error"]["code"]), (400, "lesson.invalid"))
                    self.assertIn(field, answer["error"]["message"])
                    with self.assertRaisesRegex(LessonError, field):
                        live.start("t1", body)
        for field, value in (("title", "改好了"), ("title", None), ("cue", "x")):
            beats = [{"id": "a", "changes": {}}, {"id": "b", "changes": {}, field: value}]
            body = {"classId": "c1", "design": {**DESIGN, "slides": [{**DESIGN["slides"][0], "beats": beats}]}}
            with self.subTest(beat=field, value=value), self.assertRaisesRegex(LessonError, f"beat fields.*{field}"):
                live.start("t1", body)
        for beats in ({}, "x", None, ["title"]):
            body = {"classId": "c1", "design": {**DESIGN, "slides": [{**DESIGN["slides"][0], "beats": beats}]}}
            with self.subTest(beats=beats), self.assertRaisesRegex(LessonError, "beats"):
                live.start("t1", body)
        self.assertEqual(live.of_teacher("t1"), (), "nothing was opened")

    def test_every_public_slide_field_keeps_the_version_it_always_had(self) -> None:
        self.assertEqual(set(FULL["slides"][0]), PUBLIC_SLIDE_FIELDS)
        self.assertEqual(set(FULL["slides"][0]["beats"][0]), PUBLIC_BEAT_FIELDS)
        self.assertFalse(PUBLIC_SLIDE_FIELDS & PRIVATE_SLIDE_FIELDS | PUBLIC_BEAT_FIELDS & PRIVATE_BEAT_FIELDS)
        self.assertEqual(public_design(FULL), FULL)
        noted = {**FULL, "slides": [{"notes": "讲稿", **FULL["slides"][0]}]}
        # 这两个版本号是改成白名单之前算出来的：变了，以前存下的课就对不上了。
        for aids, version in (
            ([], "sha256:c77e86903d32c1e4dc109cd97783d042af31a4ba32bea757a51f4e8b273dd947"),
            ([AID], "sha256:78253ad75f27b0434f7a8df3fc425305234a048446d18d09659b4ec3e02576e6"),
        ):
            package = {"design": FULL, "aids": aids}
            self.assertEqual(read_package(package).version_id, version)
            self.assertEqual(read_public_package(package).version_id, version)
            run = self.server.services.live.start("t1", {
                "classId": "c1", "privateDesign": noted, "aids": aids, "published": False,
            })
            self.assertEqual(run.lesson.version_id, version)

    def test_a_lesson_carries_its_generated_aids_to_every_device(self) -> None:
        status, body = self.call("/api/v1/teacher/lessons", "t1", "POST", {"classId": "c1", "design": DESIGN, "aids": [AID]})
        self.assertEqual(status, 201, body)
        run = body["lesson"]["runId"]
        for token in ("t1", "s1"):
            self.assertEqual(self.call(f"/api/v1/live/{run}/design", token), (200, {"design": DESIGN, "aids": [AID]}))
        for aids in ([{**AID, "extra": 1}], [{**AID, "type": "hanoi.tower"}], [AID, AID], {}, [1]):
            self.assertEqual(self.call("/api/v1/teacher/lessons", "t1", "POST", {"classId": "c1", "design": DESIGN, "aids": aids})[0], 400, aids)

    def test_a_teacher_publishes_and_gets_back_the_whole_lesson(self) -> None:
        root = "/api/v1/teacher/lessons/published"
        noted = {**DESIGN, "slides": [{**DESIGN["slides"][0], "notes": "先问再讲"}]}
        self.assertEqual(self.call(root, "t1"), (200, {"lessons": []}))
        status, body = self.call(root, "t1", "POST", {"design": noted, "aids": [AID], "replaces": None})
        self.assertEqual(status, 201, body)
        first = body["lesson"]
        self.assertEqual(self.call(root, "t1")[1]["lessons"], [first])
        self.assertEqual(self.call(f"{root}/hanoi-eight", "t1"), (200, {"design": noted, "aids": [AID]}))
        self.assertEqual(self.call(f"{root}/other", "t1")[0], 404)

        self.assertEqual(self.call(root, "t2"), (200, {"lessons": []}), "another teacher has their own")
        self.assertEqual(self.call(f"{root}/hanoi-eight", "t2")[0], 404)
        for path in (root, f"{root}/hanoi-eight"):
            self.assertEqual(self.call(path, "s1")[0], 404, "the notes are in there")

        again = {"design": noted, "aids": [AID], "replaces": None}
        self.assertEqual(self.call(root, "t1", "POST", again)[1]["lesson"], first, "the same version is published once")
        changed = {"design": {**noted, "title": "汉诺塔二"}, "aids": []}
        self.assertEqual(self.call(root, "t1", "POST", {**changed, "replaces": None})[0], 409, "not over a version the teacher has not seen")
        status, body = self.call(root, "t1", "POST", {**changed, "replaces": first["versionId"]})
        self.assertEqual(status, 201, body)
        self.assertEqual([item["title"] for item in self.call(root, "t1")[1]["lessons"]], ["汉诺塔二"])
        self.assertEqual(self.call(root, "t1", "POST", {"design": noted})[0], 400)

    def test_resume_uses_the_teachers_original_package_even_after_a_notes_only_edit(self) -> None:
        root = "/api/v1/teacher/lessons"
        original = {**DESIGN, "slides": [{**DESIGN["slides"][0], "notes": "A"}]}
        package = {"design": original, "aids": [AID]}
        first = self.call(root + "/published", "t1", "POST", {**package, "replaces": None})[1]["lesson"]
        self.assertEqual(self.call(root, "t1", "POST", {"privateDesign": original})[0], 400)
        start = {"classId": "c1", "privateDesign": original, "aids": [AID], "published": True}
        run = self.call(root, "t1", "POST", start)[1]["lesson"]["runId"]
        replay = type(self.server.services.live.runs)(self.server.log)
        self.assertEqual(replay.get(run).private_version, first["versionId"])
        self.assertNotIn("privateVersion", self.call("/api/v1/live", "s1")[1]["lessons"][0])
        for notes, aids in (("B", [AID]), ("C", [])):
            changed = {**DESIGN, "slides": [{**DESIGN["slides"][0], "notes": notes}]}
            first = self.call(root + "/published", "t1", "POST", {
                "design": changed, "aids": aids, "replaces": first["versionId"],
            })[1]["lesson"]
            self.assertEqual(self.call(root, "t1", "POST", start)[0], 409)
            self.claim(run)
            self.assertEqual(self.call(f"{root}/{run}/design", "t1"), (200, package))
            self.assertEqual(self.call(f"/api/v1/live/{run}/design", "s1"), (200, {**package, "design": DESIGN}))
            for token in ("s1", "t2"):
                self.assertIn(self.call(f"{root}/{run}/design", token)[0], (403, 404))
        legacy = self.open()
        self.assertEqual(self.call(f"{root}/{legacy}/design", "t1"), (200, DESIGN))
        self.assertEqual(self.call(f"{root}/{run}/design", "t1")[0], 404)

    def test_start_and_withdraw_have_only_one_winner(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        root = "/api/v1/teacher/lessons"
        package = {"design": DESIGN, "aids": [], "replaces": None}
        first = self.call(root + "/published", "t1", "POST", package)[1]["lesson"]
        start = {"classId": "c1", "privateDesign": DESIGN, "aids": [], "published": True}
        ready = threading.Barrier(2)

        def race(path, method, body):
            ready.wait(timeout=3)
            return self.call(root + path, "t1", method, body)[0]

        with ThreadPoolExecutor(2) as pool:
            opened = pool.submit(race, "", "POST", start)
            removed = pool.submit(race, "/published/hanoi-eight", "DELETE", {"versionId": first["versionId"]})
            self.assertIn((opened.result(), removed.result()), ((201, 409), (409, 200)))
        self.assertEqual(bool(self.call(root, "t1")[1]["lessons"]),
                         bool(self.call(root + "/published", "t1")[1]["lessons"]))

    def test_stale_withdrawal_and_stale_start_cannot_change_the_current_lesson(self) -> None:
        root = "/api/v1/teacher/lessons"
        path = root + "/published/hanoi-eight"
        package = {"design": DESIGN, "aids": []}
        first = self.call(root + "/published", "t1", "POST", {**package, "replaces": None})[1]["lesson"]
        updated = {**package, "aids": [AID], "replaces": first["versionId"]}
        second = self.call(root + "/published", "t1", "POST", updated)[1]["lesson"]
        self.assertEqual(self.call(path, "t1", "DELETE", {})[0], 400)
        status, body = self.call(path, "t1", "DELETE", {"versionId": first["versionId"]})
        self.assertEqual((status, body["error"]["code"]), (409, "lesson.conflict"))
        self.assertEqual(self.call(root + "/published", "t1")[1]["lessons"], [second])
        self.assertEqual(self.call(path, "t1", "DELETE", {"versionId": second["versionId"]})[0], 200)
        start = {"classId": "c1", "privateDesign": DESIGN, "aids": [AID], "published": True}
        self.assertEqual(self.call(root, "t1", "POST", start)[0], 409)
        self.assertEqual(self.call(root, "t1")[1]["lessons"], [])

    def test_a_teacher_withdraws_a_lesson_no_class_is_in(self) -> None:
        root = "/api/v1/teacher/lessons/published"
        package = {"design": DESIGN, "aids": [AID]}
        first = self.call(root, "t1", "POST", {**package, "replaces": None})[1]["lesson"]
        expected = {"versionId": first["versionId"]}
        for token in ("t2", "s1"):
            self.assertEqual(self.call(f"{root}/hanoi-eight", token, "DELETE", expected)[0], 404)
        run = self.call("/api/v1/teacher/lessons", "t1", "POST", {"classId": "c1", **package})[1]["lesson"]["runId"]
        status, body = self.call(f"{root}/hanoi-eight", "t1", "DELETE", expected)
        self.assertEqual((status, body["error"]["code"]), (409, "lesson.in_class"), "the lesson is still active")
        self.assertEqual(self.call(root, "t1")[1]["lessons"], [first])
        self.assertEqual(self.call(f"/api/v1/teacher/lessons/{run}/end", "t1", "POST", {})[0], 200)

        self.assertEqual(self.call(f"{root}/hanoi-eight", "t1", "DELETE", expected)[0], 200)
        self.assertEqual(self.call(root, "t1"), (200, {"lessons": []}))
        self.assertEqual(self.call(f"{root}/hanoi-eight", "t1")[0], 404)
        self.assertEqual(self.call(f"{root}/hanoi-eight", "t1", "DELETE", expected)[0], 404, "once")
        self.assertEqual(self.call(root, "t1", "POST", {**package, "replaces": None})[0], 201, "it can be published again")
        self.assertEqual(len(self.call(root, "t1")[1]["lessons"]), 1)

    def test_seats_follow_the_latest_parts_whenever_they_come(self) -> None:
        run = self.open()
        early = self.stream(run, "s1")
        self.assertEqual(early.next(), {"view": {"whole": True, "teacher": False, "parts": {}}})
        teacher = self.stream(run, "t1")
        self.assertTrue(early.next()["view"]["teacher"])
        presenter = self.claim(run)["presenter"]
        self.assertEqual(self.write(run, presenter, 1, {"place": 1, "tower": [3, 2, 1]})[0], 200)
        self.assertEqual(early.next()["view"]["parts"], {"place": 1, "tower": [3, 2, 1]})
        self.assertEqual(self.write(run, presenter, 2, {"place": 2})[0], 200)
        self.assertEqual(early.next()["view"], {"whole": False, "teacher": True, "parts": {"place": 2}})
        self.assertEqual(self.write(run, presenter, 2, {"place": 1})[0], 200, "a late copy is accepted and ignored")
        self.assertEqual(self.write(run, presenter, 3, {"place": 2})[0], 200, "the same value is not news")
        self.assertEqual(self.write(run, presenter, 4, {"place": 3, "tower": None})[0], 200)
        self.assertEqual(early.next()["view"]["parts"], {"place": 3, "tower": None}, "a part that is gone is said to be gone")
        late = self.stream(run, "s2")
        self.assertEqual(late.next()["view"], {"whole": True, "teacher": True, "parts": {"place": 3}})
        teacher.close()
        self.assertEqual(early.next()["view"], {"whole": False, "teacher": False, "parts": {}})

    def test_only_the_teacher_presents_and_only_from_the_latest_page(self) -> None:
        run = self.open()
        self.assertEqual(self.write(run, "anyone", 1, {"place": 1})[1]["error"]["code"], "lesson.unclaimed")
        first = self.claim(run)["presenter"]
        self.write(run, first, 5, {"place": 1})
        for token, status in (("s1", 403), ("s3", 404), ("t2", 404)):
            self.assertEqual(self.call(f"/api/v1/live/{run}/present", token, "POST", {})[0], status)
            self.assertEqual(self.write(run, first, 6, {"place": 9}, token=token)[0], status, "even with the presenter's token")
            self.assertIn(self.call(f"/api/v1/teacher/lessons/{run}/end", token, "POST", {})[0], (403, 404))
        self.assertEqual(self.call(f"/api/v1/live/{run}/messages", "s1", "POST", {"message": {"kind": "go"}})[0], 403)
        again = self.claim(run)
        self.assertEqual(again["parts"], {"place": 1}, "a page that takes over starts from what the class sees")
        status, body = self.write(run, first, 7, {"place": 9})
        self.assertEqual((status, body["error"]["code"]), (409, "lesson.superseded"))
        self.assertEqual(self.write(run, again["presenter"], 1, {"place": 2})[0], 200)

    def test_exploration_follows_presenter_and_sequence_even_after_takeover(self) -> None:
        run = self.open()
        first = self.claim(run)["presenter"]
        grant = {"id": "first", "code": False, "mode": "open", "seed": {}}
        opened = {"exploration": {"tool": grant}}
        paused = {"exploration": {"tool": {**grant, "mode": "paused"}}}
        self.assertEqual(self.write(run, first, 1, opened, token="s1")[0], 403)
        self.assertEqual(self.write(run, first, 2, opened)[0], 200)
        self.assertEqual(self.write(run, first, 3, paused)[0], 200)
        self.write(run, first, 3, opened)
        self.write(run, first, 2, opened)
        self.assertEqual(self.claim(run)["parts"], paused)
        self.assertEqual(self.write(run, first, 4, opened)[0], 409)
        self.assertEqual(self.stream(run, "s2").next()["view"]["parts"], paused)

    def test_showcase_blocks_personal_reports_and_collection_until_ended(self) -> None:
        from picopg.server.domains.live.broker import Seat
        from picopg.server.domains.live.runs import LessonError
        views = self.server.services.live.views
        run = self.open()
        seat = Seat("s1", "laptop")
        token = self.claim(run)["presenter"]
        grant = dict(id="g", mode="open", allowed=[])
        self.write(run, token, 1, {"place": {"slide": "here"}, "exploration": {"x": grant},
                                   "showcase": {"author": "s2", "view": {"place": {"slide": "there"}}}})
        body = dict(connection=views.connect(run, seat), version=self.mark(run, 1), slide="there", seq=1, whole=True,
                    states={"x": dict(id="g", phase="personal", allowed=[])})
        with self.assertRaises(LessonError):
            views.collect(run, ["s1"], seat, "here")
        for wrong in ({}, {"states": {}, "slide": "here"}):
            with self.assertRaises(LessonError):
                views.report(run, seat, body | wrong)
        views.report(run, seat, body | {"states": {}})
        self.assertEqual(views.observe(run, (seat,), 0, None)["seats"][0]["slide"], "there", "where a seat looks is not where the teacher stands")
        self.write(run, token, 2, {"showcase": None})
        views.report(run, seat, body | {"seq": 2, "slide": "here", "version": self.mark(run, 2)})

    def test_a_showcase_is_one_public_page_of_a_student_in_this_class(self) -> None:
        run = self.open()
        token = self.claim(run)["presenter"]
        view = {"place": {"slide": "p"}, "gaps": [], "p/tower/world": 1, "p/beat": 2}
        for wrong in (
            {"author": "s3", "view": view}, {"author": "", "view": view}, {"author": "s1"}, "s1",
            {"author": "s1", "view": view, "hint": "only for you"},
            *({"author": "s1", "view": view | extra} for extra in (
                {"exploration": {"x": {"hint": "private"}}}, {"showcase": {}}, {"other/tower/world": 1}, {"pp/tower": 1},
                {"place": {"slide": "p", "hint": "private"}}, {"place": {}},
            )),
        ):
            self.assertEqual(self.write(run, token, 1, {"place": {"slide": "p"}, "showcase": wrong})[0], 400, wrong)
        self.assertEqual(self.claim(run)["parts"], {}, "a refused showcase leaves nothing behind")
        token = self.claim(run)["presenter"]
        self.assertEqual(self.write(run, token, 1, {"place": {"slide": "q"}, "showcase": {"author": "s1", "view": view}})[0], 200)

    def test_device_control_is_private_and_survives_takeover(self) -> None:
        from picopg.server.domains.live.broker import Seat
        from picopg.server.domains.live.runs import LessonError
        views = self.server.services.live.views
        run = self.open()
        a, b = Seat("s1", "laptop"), Seat("s1", "phone")
        public = dict(id="base", revision="r1", mode="open", allowed=["move"])
        private = dict(id="new", revision="r2", mode="paused", hint="Only laptop", ink=[[[0.2, 0.3], [0.4, 0.5]]])
        grant = dict(public, devices={'["s1","laptop"]': private})
        first = self.claim(run)["presenter"]
        self.write(run, first, 1, {"place":{"slide":"here"}, "exploration":{"scope":grant}})
        self.assertEqual(json.loads(views.since(run, 0, a)[1])["exploration"]["scope"], public | private)
        self.assertEqual(json.loads(views.since(run, 0, b)[1])["exploration"]["scope"], public)
        self.assertEqual(self.claim(run)["parts"]["exploration"]["scope"], grant)
        self.assertEqual(self.write(run, first, 2, {"exploration":{}})[0], 409)
        body = dict(connection=views.connect(run, a), version=self.mark(run, 1), slide="here", seq=1, whole=True)
        state = dict(id="new", revision="r2", phase="paused", allowed=[])
        for wrong in (dict(id="base"), dict(revision="r1"), dict(phase="watch"), dict(phase="personal"), dict(phase=["paused"]), dict(note="x")):
            with self.assertRaises(LessonError):
                views.report(run, a, body | {"states":{"scope":state | wrong}})
        views.report(run, a, body | {"states":{"scope":state}})
        self.assertEqual(views.observe(run, (a,), 0, None)["seats"][0]["states"]["scope"], state)
        state.pop("allowed")
        self.assertEqual(views.report(run, a, body | {"seq": 2, "states":{"scope":state}})["seq"], 2, "nobody has to echo it any more")

    def test_a_device_is_known_by_who_it_is_not_by_how_its_name_was_written(self) -> None:
        from picopg.server.domains.live.broker import Seat
        views = self.server.services.live.views
        run = self.open()
        presenter = self.claim(run)["presenter"]
        seat = Seat("小明", 'pad "2"')
        told = {"mode": "paused", "later": {"kinds": "of help"}}
        for seq, key in enumerate((json.dumps(["小明", 'pad "2"']), json.dumps(["小明", 'pad "2"'], ensure_ascii=False, indent=1)), 1):
            grant = {"id": "g", "mode": "open", "revision": seq, "devices": {key: told}}
            self.assertEqual(self.write(run, presenter, seq, {"exploration": {"scope": grant}})[0], 200)
            self.assertEqual(json.loads(views.since(run, 0, seat)[1])["exploration"]["scope"], {"id": "g", "revision": seq} | told)
            self.assertEqual(json.loads(views.since(run, 0, Seat("小明", "phone"))[1])["exploration"]["scope"],
                             {"id": "g", "revision": seq, "mode": "open"})
        kept = self.claim(run)
        for devices in ({"s1": told}, {'["s1"]': told}, {'["s1",2]': told}, {'["s1","a"]': "paused"}, ["s1"]):
            wrong = {"place": {"slide": "p"}, "exploration": {"scope": {"id": "g", "devices": devices}}}
            self.assertEqual(self.write(run, kept["presenter"], 1, wrong)[0], 400, devices)
        self.assertEqual(self.claim(run)["parts"], kept["parts"], "a refused instruction leaves nothing behind")

    def test_a_seat_that_arrives_as_the_class_ends_is_told_there_is_none(self) -> None:
        run = self.open()
        live = self.server.services.live
        joining = live.broker.open

        def ended_meanwhile(run_id, seat):
            live.end("t1", run)
            return joining(run_id, seat)

        live.broker.open = ended_meanwhile
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.stream(run, "s1")
        refused.exception.close()
        self.assertEqual(refused.exception.code, 404)
        self.assertEqual(live.broker.seats(run), ())

    def test_a_seat_that_arrives_while_the_teacher_connects_is_not_missed(self) -> None:
        from picopg.server.domains.live.broker import Broker, Seat
        broker = Broker()
        lock, seat, arrived = broker._lock, Seat("s1", "laptop"), []

        class Between:
            """教师那边每放开一次锁，都给学生一个插进来的机会。"""

            def __enter__(self):
                lock.acquire()

            def __exit__(self, *_):
                lock.release()
                if not arrived:
                    arrived.append(True)
                    broker.open("r", seat)

        broker._lock = Between()
        box = broker.open("r", None)
        self.assertIn({"presence": {**seat.value(), "online": True}}, [json.loads(item) for item in box.events.queue])

    def test_reports_are_isolated_per_replica(self) -> None:
        from picopg.server.domains.live.broker import Seat
        from picopg.server.domains.live.stage import StaleConnection
        views = self.server.services.live.views
        run = self.open()
        a, b = Seat("s1", "laptop"), Seat("s1", "phone")
        views.write(run, views.claim(run), 1, {"place": {"slide": "here"}})
        first, second = views.connect(run, a), views.connect(run, b)
        body = dict(connection=first, seq=1, whole=True, version=self.mark(run, 1), slide="here", states={})
        with self.assertRaises(StaleConnection):
            views.report(run, b, body)
        views.report(run, a, body)
        views.report(run, b, body | {"connection": second})
        views.disconnect(run, a, first)
        with self.assertRaises(StaleConnection):
            views.report(run, a, body)
        rows = views.observe(run, (b,), 0, None)["seats"]
        self.assertEqual([(row["replicaId"], row["connected"]) for row in rows], [("laptop", False), ("phone", True)])

    def test_help_needs_no_report_and_is_bound_to_a_seat_and_request(self) -> None:
        run = self.open()
        live = f"/api/v1/live/{run}/"
        teacher = f"/api/v1/teacher/lessons/{run}/"
        stream = _Stream(self.base, live + "events", "s1", report=True)
        self.streams.append(stream)
        self.assertEqual(stream.next()["hand"], {"raised": None, "resolved": None})

        def send(hand, token="s1"):
            return self.call(live + "hand", token, "POST", {"hand": hand})

        self.assertEqual(send("one"), (200, {"raised": "one", "resolved": None}), "nobody is presenting yet, and no picture has come")
        self.assertEqual(stream.next()["hand"]["raised"], "one")
        row = self.call(live + "observe", "t1", "POST", {})[1]["seats"][0]
        self.assertEqual((row["hand"], row["principalId"], "slide" in row), ("one", "s1", False))
        self.assertEqual(self.stream(run, "t1").next()["presence"]["online"], True)
        self.assertEqual(stream.next()["hand"]["raised"], "one", "the teacher came online")
        for token, status in (("t1", 403), ("s3", 404), ("t2", 404)):
            self.assertEqual(send("x", token)[0], status)
        for bad in ("", " ", None, 3, "x" * 65):
            self.assertEqual(send(bad)[0], 400)
        resolve = dict(seat=dict(principalId="s1", replicaId="laptop"), hand="one")
        for route, data in (("resolve", resolve), ("collect", {"all": True, "slide": "p"}), ("collect", {})):
            for token in ("s1", "s2", "t2"):
                self.assertIn(self.call(teacher + route, token, "POST", data)[0], (403, 404))
        for route in ("work", "work/design", "work/sha256%3A0/entries/0"):
            for token in ("s1", "s2", "t2"):
                self.assertEqual(self.call(teacher + route, token)[0], 404)
        self.assertEqual(self.call(teacher + "resolve", "t1", "POST", resolve)[0], 200)
        self.assertEqual(stream.next()["hand"], {"raised": None, "resolved": "one"}, "the student hears it without asking")
        self.assertEqual(send("one")[1], {"raised": None, "resolved": "one"}, "a late copy does not raise it again")
        self.assertEqual(send("two")[1]["raised"], "two")
        self.call(teacher + "resolve", "t1", "POST", resolve)
        self.assertEqual(send("two")[1]["raised"], "two", "handling the first leaves the second up")
        self.assertEqual(send("one")[1]["raised"], "two", "a copy of the first that comes last does not take its place")

    def test_a_picture_that_starts_over_never_reuses_a_version(self) -> None:
        from picopg.server.domains.live.stage import LessonViews
        from picopg.server.domains.live.broker import Seat
        before, after = LessonViews(), LessonViews()
        for views, slide in ((before, "old"), (after, "new")):
            views.write("r", views.claim("r"), 1, {"place": {"slide": slide}})
        known = before.observe("r", (), 0, None)["version"]
        self.assertEqual(before.observe("r", (), 0, known)["teacher"], {})
        self.assertEqual(after.observe("r", (), 0, known)["teacher"], {"place": {"slide": "new"}})
        from picopg.server.domains.live.runs import LessonError
        seat = Seat("s1", "laptop")
        body = dict(connection=after.connect("r", seat), version=known, slide="new", seq=1, whole=True, states={})
        for version in (known, 1, None, after.mark("r", 2), after.mark("r", 1) + "x"):
            with self.assertRaises(LessonError):
                after.report("r", seat, body | {"version": version})
        after.report("r", seat, body | {"version": after.mark("r", 1)})

    def collecting(self, seats: int = 1):
        """一个开放了的实验和几台设备；answer 让一台设备照收到的要求交出一份。"""
        from picopg.server.domains.live.broker import Seat
        run = self.open()
        views = self.server.services.live.views
        presenter = self.claim(run)["presenter"]
        grant = dict(id="g", mode="open", allowed=["move"])
        self.write(run, presenter, 1, {"place": {"slide": "p"}, "exploration": {"scope": grant}, "p/other/v": "background"})
        found = [Seat("s1", str(index)) for index in range(seats)]
        connections = {seat: views.connect(run, seat) for seat in found}
        seqs = dict.fromkeys(found, 0)

        def report(seat, version=1, whole=True, id="g", **body):
            seqs[seat] += 1
            states = {"scope": dict(id=id, phase="personal", allowed=["move"])}
            return views.report(run, seat, dict(connection=connections[seat], seq=seqs[seat], version=self.mark(run, version),
                                                slide="p", whole=whole, states=states) | body)

        def asked(seat, version=1, **body):
            for _ in range(300):
                if capture := report(seat, version, **body)["capture"]:
                    return capture
                time.sleep(.01)
            self.fail("nothing was asked")

        return run, views, presenter, grant, found, report, asked

    def test_collection_requests_fresh_work_beyond_the_visible_page(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from picopg.server.domains.live.evidence import Collections
        from picopg.server.domains.live.runs import LessonError
        run, views, _, _, seats, report, asked = self.collecting(6)
        lesson = self.server.services.live.runs.get(run)
        views.observe(run, tuple(seats), 0, None)
        for seat in seats:
            report(seat, changes={"scope": {"p/item/value": "stale"}})
        with self.assertRaises(LessonError):
            views.collect(run, ["s1"], None, "elsewhere")
        with ThreadPoolExecutor() as pool:
            task = pool.submit(views.collect, run, ["s1", "s2"], None, "p")
            for seat in seats:
                capture = asked(seat)
                parts = {"place": {"slide": "p"}, "p/item/value": seat.replica_id}
                report(seat, capture=capture, changes={"scope": parts})
                report(seat, whole=False, changes={"scope": {"p/item/value": "later"}})
            capture = task.result()
        self.assertEqual(len(capture["results"]), 6)
        self.assertEqual(capture["missing"], [{"principalId": "s2", "reason": "absent"}])
        with tempfile.TemporaryDirectory() as directory:
            batch = Collections(Path(directory)).save(lesson, "t1", capture)
            reopened = Collections(Path(directory))
            self.assertEqual(reopened.list(lesson), [batch])
            for index, row in enumerate(batch["entries"]):
                saved = reopened.read(lesson, batch["id"], index)
                self.assertEqual(saved["scopes"]["scope"]["p/item/value"], row["replicaId"])
                self.assertEqual(saved["teacher"], {"place": {"slide": "p"}, "p/other/v": "background"})

    def test_work_collected_before_entries_had_their_own_background_still_opens(self) -> None:
        from picopg.server.domains.live.evidence import Collections
        run = self.open()
        lesson = self.server.services.live.runs.get(run)
        work = self.server.services.live.work
        assert work is not None
        states = {"scope": {"id": "g", "revision": "r", "phase": "paused", "allowed": []}}
        shared = {"place": {"slide": "p"}, "p/other/v": "shared"}
        entries = [{"principalId": name, "replicaId": "laptop", "received": 1.5, "seq": 3, "states": states,
                    "snapshot": work._save(work.snapshots, lesson, {"scope": {"p/item/value": name}})} for name in ("s1", "s2")]
        old = {"runId": run, **lesson.lesson.value(), "collectedBy": "t1", "at": "2026-12-16T00:00:00Z", "version": 7, "slide": "p",
               "entries": entries, "missing": [], "background": work._save(work.snapshots, lesson, shared)}
        old_id = work._save(work.batches, lesson, old)
        seat = {"principalId": "s1", "replicaId": "laptop"}
        new = work.save(lesson, "t1", {"slide": "p", "missing": [], "results": [
            {"seat": seat, "received": 2.5, "seq": 4, "states": states, "version": "e.9", "scopes": {}, "background": {"place": {"slide": "p"}, "p/other/v": "own"}},
        ]})
        stored = {path: path.read_bytes() for path in work.index.parent.rglob("*") if path.is_file()}
        base = f"/api/v1/teacher/lessons/{run}/work"
        batches = self.call(base, "t1")[1]["batches"]
        self.assertEqual([batch["id"] for batch in batches], [new["id"], old_id])
        self.assertEqual(batches[1], {**old, "id": old_id})
        for index, name in enumerate(("s1", "s2")):
            self.assertEqual(self.call(f"{base}/{quote(old_id)}/entries/{index}", "t1"),
                             (200, {"teacher": shared, "scopes": {"scope": {"p/item/value": name}}}))
        self.assertEqual(self.call(f"{base}/{quote(new['id'])}/entries/0", "t1")[1]["teacher"]["p/other/v"], "own")
        self.assertEqual(self.call(f"{base}/design", "t1"), self.call(f"/api/v1/live/{run}/design", "s1"))
        for wrong in ("2", "-1", "x", "\u0661"):
            self.assertEqual(self.call(f"{base}/{quote(old_id)}/entries/{quote(wrong)}", "t1")[1]["error"]["code"], "lesson.invalid")
        self.assertEqual(self.call(f"{base}/sha256%3A{'0' * 64}/entries/0", "t1")[1]["error"]["code"], "lesson.missing")
        self.assertEqual(self.call(base, "t1", "POST", {})[0], 405, "reading is a GET")
        self.assertEqual(Collections(work.index.parent).read(lesson, old_id, 0)["teacher"], shared, "also after a restart")
        self.assertEqual({path: path.read_bytes() for path in work.index.parent.rglob("*") if path.is_file()}, stored, "reading rewrites nothing")

    def test_a_teacher_who_goes_on_demonstrating_does_not_spoil_a_collection(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        run, views, presenter, _, (first, second), report, asked = self.collecting(2)
        mine = {"scope": {"place": {"slide": "p"}, "p/item/value": "mine"}}
        self.write(run, presenter, 2, {"p/other/v": "before"})
        with ThreadPoolExecutor() as pool:
            task = pool.submit(views.collect, run, ["s1"], None, "p")
            capture = asked(first, 2)
            self.write(run, presenter, 3, {"p/other/v": "shown to the second"})
            self.write(run, presenter, 4, {"p/other/v": "shown to nobody yet", "q/else": 1})
            # 还停在开始收集之前那一版：配不出当时的背景，不收，也不算错。
            self.assertEqual(report(second, 1, capture=asked(second, 1), changes=mine)["capture"] is not None, True)
            report(first, 2, capture=capture, changes=mine)
            report(second, 3, capture=asked(second, 3), changes=mine)
            got = task.result()
        self.assertEqual(got["missing"], [])
        self.assertEqual([(item["background"]["p/other/v"], item["version"]) for item in got["results"]],
                         [("before", self.mark(run, 2)), ("shown to the second", self.mark(run, 3))])
        self.assertNotIn("q/else", got["results"][1]["background"])
        self.assertNotIn("exploration", got["results"][1]["background"])

    def test_turning_the_page_keeps_what_came_in_and_a_reset_is_not_the_old_experiment(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        run, views, presenter, grant, (first, second, third), report, asked = self.collecting(3)
        mine = {"scope": {"place": {"slide": "p"}, "p/item/value": "mine"}}
        with ThreadPoolExecutor() as pool:
            task = pool.submit(views.collect, run, ["s1"], None, "p")
            report(first, capture=asked(first), changes=mine)
            key = json.dumps(["s1", third.replica_id], separators=(",", ":"))
            self.write(run, presenter, 2, {"exploration": {"scope": grant | {"devices": {key: {"id": "new"}}}}})
            report(third, 2, id="new", capture=asked(third, 2, id="new"), changes=mine)
            self.write(run, presenter, 3, {"place": {"slide": "q"}})
            got = task.result()
        self.assertEqual([item["seat"]["replicaId"] for item in got["results"]], [first.replica_id])
        self.assertEqual({item["replicaId"]: item["reason"] for item in got["missing"]}, {second.replica_id: "moved", third.replica_id: "reset"})

    def test_private_reports_follow_connection_seat_and_experiment(self) -> None:
        run = self.open()
        presenter = self.claim(run)["presenter"]
        grant = {"id": "a", "mode": "open", "allowed": ["move"]}
        self.write(run, presenter, 1, {"place": {"slide": "here"}, "exploration": {"scope": grant}})
        base = f"/api/v1/live/{run}/"

        def connect():
            stream = _Stream(self.base, base + "events", "s1", report=True)
            self.streams.append(stream)
            return stream.next()["connection"]

        def send(token="s1", **values):
            return self.call(base + "report", token, "POST", body | values)[0]

        def read():
            return self.call(base + "observe", "t1", "POST", {})[1]["seats"][0]

        body = dict(connection=connect(), whole=True, version=self.mark(run, 1), seq=1, slide="here",
                    states={"scope": {"id":"a", "phase":"personal", "allowed":["move"]}})
        read()
        self.assertEqual(send("s2"), 409)
        self.assertEqual(send("t1"), 403)
        self.assertEqual(send("s3"), 404)
        self.assertEqual(self.call(base+"observe", "s1", "POST", {})[0], 403)
        self.assertEqual(self.call(base+"observe", "t2", "POST", {})[0], 404)
        self.assertEqual(send(changes={"scope":{"x":1}}), 200)
        self.assertEqual(send(seq=2, whole=False, changes={"scope":{"y":2}}), 200)
        self.assertEqual(send(changes={"scope":{"x":0}}), 200)
        self.assertEqual(read()["scopes"], {"scope":{"x":1,"y":2}})
        new = connect()
        self.assertEqual(send(seq=3), 409)
        self.assertEqual(send(connection=new, whole=False), 400)
        self.write(run, presenter, 2, {"exploration": {"scope": {**grant, "id":"b"}}})
        self.assertEqual(send(connection=new, version=self.mark(run, 2)), 400)
        self.assertEqual(send(connection=new), 400)
        self.call(f"/api/v1/teacher/lessons/{run}/end", "t1", "POST", {})
        self.assertEqual(send(connection=new), 404)

    def test_ending_or_replacing_a_lesson_closes_every_stream(self) -> None:
        run = self.open()
        seat = self.stream(run, "s1")
        seat.next()
        second = self.open()
        self.assertEqual(seat.next(), {"ended": True})
        self.assertIsNone(seat.next())
        seat = self.stream(second, "s1")
        seat.next()
        self.assertEqual(self.call(f"/api/v1/teacher/lessons/{second}/end", "t1", "POST", {})[0], 200)
        self.assertEqual(seat.next(), {"ended": True})
        self.assertEqual(self.call(f"/api/v1/live/{second}/design", "s1")[0], 404)

    def test_the_log_remembers_the_lesson_across_a_restart(self) -> None:
        run = self.open()
        again = type(self.server.services.live.runs)(self.server.log)
        self.assertEqual(again.get(run).value(), self.server.services.live.runs.get(run).value())

    def test_looking_up_a_known_run_only_checks_its_own_class_log(self) -> None:
        first = self.open()
        other = self.call("/api/v1/teacher/lessons", "t2", "POST", {"classId": "c2", "design": DESIGN})[1]["lesson"]["runId"]
        self.assertNotEqual(first, other)
        store = self.server.log.store
        log_id_scans = 0
        touched_logs: list[str] = []
        real_log_ids = store.log_ids
        real_read = store.read

        def counted_log_ids():
            nonlocal log_id_scans
            log_id_scans += 1
            return real_log_ids()

        def counted_read(log_id, after, limit):
            touched_logs.append(log_id)
            return real_read(log_id, after, limit)

        store.log_ids = counted_log_ids  # type: ignore[method-assign]
        store.read = counted_read  # type: ignore[method-assign]
        try:
            found = self.server.services.live.runs.get(first)
            self.assertIsNotNone(found)
            self.assertEqual(log_id_scans, 0, "known run_id lookup must not scan all store log_ids")
            self.assertEqual(touched_logs, ["class/c1/lessons"])
        finally:
            store.log_ids = real_log_ids  # type: ignore[method-assign]
            store.read = real_read  # type: ignore[method-assign]


if __name__ == "__main__":
    unittest.main()
