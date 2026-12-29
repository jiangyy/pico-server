"""What a teacher showed in class: kept while teaching, checked and released afterwards, read by that class only."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from picopg.server.bootstrap.app import PicoPGHttpServer, build_server
from picopg.server.domains.auth.model import PrincipalSession
from tests.test_live import _call, _Stream

NOTES, GHOST = "MARK-讲稿", "MARK-引导代码"
PRIVATE = (NOTES, GHOST)
AID = {"type": "aid.fan", "title": "风扇", "description": "转", "model": {"source": "({})"}, "view": {"source": "({})"}}
SLIDES = [
    {"id": "one", "title": "一", "objects": [{"id": "code"}, {"id": "board"}], "beats": [{"id": "b1", "changes": {}}]},
    {"id": "two", "title": "二", "objects": [{"id": "code"}], "beats": []},
]
DESIGN = {"schemaVersion": 3, "id": "for", "title": "循环", "slides": SLIDES}
TAUGHT = {**DESIGN, "slides": [
    {**slide, "notes": NOTES, "writing": [{"object": "code", "beat": None, "code": GHOST}]} for slide in SLIDES
]}


def frame(source: str, slide: str = "one", beat: str | None = None) -> dict:
    return {"slide": slide, "beat": beat, "parts": {
        f"{slide}/beat": beat, f"{slide}/code/code": {"source": source, "ranSource": None},
    }}


class School:
    """一个数据目录上的 Server；重启就是在同一个目录上再开一个。"""

    def __init__(self, root: Path) -> None:
        self.server: PicoPGHttpServer = build_server(root, port=0, token="op", principal_sessions=[
            PrincipalSession.create(name, "web", name, {}, ()) for name in ("t1", "t2", "s1", "s2", "s3")
        ])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class LessonExamplesTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.school = School(self.root)
        self.addCleanup(lambda: self.school.close())
        rosters = self.school.server.services.class_rosters
        rosters.replace("c1", ["t1"], ["s1", "s2"])
        rosters.replace("c2", ["t2"], ["s3"])

    def restart(self) -> None:
        self.school.close()
        self.school = School(self.root)

    def call(self, path: str, token: str, method: str = "GET", value: object | None = None):
        return _call(self.school.base, path, token, method, value)

    def post(self, path: str, value: object, token: str = "t1"):
        return self.call(path, token, "POST", value)

    def ok(self, answer):
        self.assertEqual(answer[0], 200, answer[1])
        return answer[1]

    def refused(self, answer, status: int, code: str) -> None:
        self.assertEqual((answer[0], answer[1]["error"]["code"]), (status, code), answer[1])

    def start(self) -> str:
        status, body = self.post("/api/v1/teacher/lessons", {
            "classId": "c1", "privateDesign": TAUGHT, "aids": [AID], "published": False,
        })
        self.assertEqual(status, 201, body)
        self.run_id = body["lesson"]["runId"]
        self.lesson = f"/api/v1/teacher/lessons/{self.run_id}"
        self.reading = f"/api/v1/live/{self.run_id}/released"
        return self.run_id

    def claim(self) -> str:
        return self.ok(self.post(f"/api/v1/live/{self.run_id}/present", {}))["presenter"]

    def save(self, presenter: str, *frames: dict, token: str = "t1"):
        return self.post(f"{self.lesson}/examples", {"presenter": presenter, "frames": list(frames)}, token)

    def release(self, replaces: str | None, *frames: dict, scopes: tuple[str, ...] = ("one/code",)):
        return self.post(f"{self.lesson}/release", {
            "replaces": replaces, "frames": list(frames), "scopes": list(scopes),
        })

    def withdraw(self, revision: str | None):
        return self.post(f"{self.lesson}/release", {"replaces": revision, "withdraw": True})

    def end(self) -> None:
        self.ok(self.post(f"{self.lesson}/end", {}))

    def examples(self, query: str = "") -> dict:
        return self.ok(self.call(f"{self.lesson}/examples{query}", "t1"))

    def released(self, token: str) -> list[str]:
        return [run["runId"] for run in self.ok(self.call("/api/v1/live/released", token))["lessons"]]

    def class_log(self) -> list[dict]:
        store = self.school.server.services.log.store
        return [dict(record.data) for record in store.read("class/c1/lessons", None, 1000).records]

    def test_what_was_shown_is_there_after_class_though_nothing_was_collected(self) -> None:
        self.start()
        presenter = self.claim()
        self.ok(self.save(presenter, frame("1"), frame("2", beat="b1")))
        self.ok(self.save(presenter, frame("3", "two"), frame("22", beat="b1")))
        self.end()
        self.assertEqual(self.examples(), {
            "lesson": self.ok(self.call("/api/v1/teacher/lessons/taught", "t1"))["lessons"][0],
            "package": {"design": DESIGN, "aids": [AID]},
            "frames": [frame("1"), frame("22", beat="b1"), frame("3", "two")],
            "scopes": [], "revision": None, "published": False,
        })

    def test_saving_a_frame_again_writes_nothing_and_an_empty_one_goes_back_to_the_design(self) -> None:
        self.start()
        presenter = self.claim()
        self.ok(self.save(presenter, frame("1"), frame("2", "two")))
        written = len(self.class_log())
        self.ok(self.save(presenter, frame("1")))
        self.ok(self.save(presenter))
        self.assertEqual(len(self.class_log()), written)
        self.ok(self.save(presenter, {**frame("1"), "parts": {}}))
        self.assertEqual(self.examples()["frames"], [frame("2", "two")])

    def test_only_the_page_presenting_now_writes_and_only_during_class(self) -> None:
        self.start()
        self.refused(self.save("x", frame("1")), 409, "lesson.unclaimed")
        first = self.claim()
        self.refused(self.save(first, frame("1"), token="s1"), 403, "lesson.forbidden")
        self.refused(self.save(first, frame("1"), token="t2"), 404, "lesson.not_found")
        self.refused(self.save(first, frame("1"), token="s3"), 404, "lesson.not_found")
        second = self.claim()
        self.refused(self.save(first, frame("old")), 409, "lesson.superseded")
        self.ok(self.save(second, frame("new")))
        self.restart()
        self.refused(self.save(second, frame("1")), 409, "lesson.unclaimed")
        third = self.claim()
        self.ok(self.save(third, frame("2", "two")))
        self.end()
        self.refused(self.save(third, frame("late")), 404, "lesson.not_found")
        self.assertEqual(self.examples()["frames"], [frame("new"), frame("2", "two")])

    def test_a_new_lesson_for_the_class_closes_the_old_draft(self) -> None:
        self.start()
        presenter, old = self.claim(), self.lesson
        self.ok(self.save(presenter, frame("1")))
        self.start()
        self.refused(self.post(f"{old}/examples", {"presenter": presenter, "frames": [frame("2")]}), 404, "lesson.not_found")
        self.assertEqual(self.examples()["frames"], [], "each lesson has its own")

    def test_saves_that_arrive_together_all_stay_and_none_lands_after_the_end(self) -> None:
        self.start()
        presenter = self.claim()
        places = [("one", None), ("one", "b1"), ("two", None)]
        with ThreadPoolExecutor(3) as pool:
            answers = list(pool.map(lambda at: self.save(presenter, frame("x", *at)), places))
        self.assertEqual([status for status, _ in answers], [200] * 3)
        self.assertEqual({(item["slide"], item["beat"]) for item in self.examples()["frames"]}, set(places))

        with ThreadPoolExecutor(9) as pool:
            saves = [pool.submit(self.save, presenter, frame(str(n))) for n in range(8)]
            pool.submit(self.end).result()
            taken = [str(n) for n, save in enumerate(saves) if save.result()[0] == 200]
        self.assertTrue(all(save.result()[0] in (200, 404) for save in saves))
        [kept] = [item for item in self.examples()["frames"] if (item["slide"], item["beat"]) == ("one", None)]
        self.assertIn(kept["parts"]["one/code/code"]["source"], [*taken, "x"])
        kinds = [data["type"] for data in self.class_log()]
        self.assertEqual(kinds[-1], "lesson.ended")

    def test_the_teacher_corrects_releases_again_and_withdraws(self) -> None:
        self.start()
        self.ok(self.save(self.claim(), frame("half", beat="b1"), frame("kept", "two")))
        self.refused(self.release(None), 409, "lesson.in_class")
        self.end()
        for token in ("s1", "s2", "s3", "t1", "t2"):
            self.refused(self.call(self.reading, token), 404, "lesson.not_found")
            self.assertEqual(self.released(token), [])

        first = self.ok(self.release(None, frame("whole", beat="b1"), scopes=("one/code", "two/code")))
        self.assertEqual(first["frames"], [frame("whole", beat="b1"), frame("kept", "two")])
        self.assertEqual((first["scopes"], first["published"]), (["one/code", "two/code"], True))
        for token in ("s1", "s2"):
            self.assertEqual(self.ok(self.call(self.reading, token)), first)
            self.assertEqual(self.released(token), [self.run_id])
        for token in ("s3", "t1", "t2"):
            self.refused(self.call(self.reading, token), 404, "lesson.not_found")
            self.assertEqual(self.released(token), [])

        self.assertEqual(self.examples(), first, "the teacher goes on from what is released")
        self.assertEqual(self.examples("?draft=1")["frames"], [frame("half", beat="b1"), frame("kept", "two")])
        self.refused(self.release(None, frame("stale")), 409, "lesson.conflict")
        second = self.ok(self.release(first["revision"], {**frame("", "two"), "parts": {}}))
        self.assertEqual((second["frames"], second["scopes"]), ([frame("whole", beat="b1")], ["one/code"]))
        self.assertEqual(self.ok(self.call(self.reading, "s1")), second)

        self.refused(self.withdraw(first["revision"]), 409, "lesson.conflict")
        gone = self.ok(self.withdraw(second["revision"]))
        self.assertEqual((gone["frames"], gone["scopes"], gone["published"]), (second["frames"], ["one/code"], False))
        self.refused(self.call(self.reading, "s1"), 404, "lesson.not_found")
        self.assertEqual(self.released("s1"), [])
        self.refused(self.withdraw(gone["revision"]), 409, "lesson.conflict")
        self.refused(self.release(second["revision"]), 409, "lesson.conflict")
        self.assertEqual(self.ok(self.release(gone["revision"]))["frames"], second["frames"])
        self.assertEqual(self.released("s1"), [self.run_id])

    def test_two_releases_from_the_same_revision_have_one_winner(self) -> None:
        self.start()
        self.end()
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(lambda source: self.release(None, frame(source)), ("a", "b")))
        self.assertEqual(sorted(status for status, _ in answers), [200, 409])
        [won] = [body for status, body in answers if status == 200]
        self.assertEqual(self.ok(self.call(self.reading, "s1")), won)

    def test_a_restart_keeps_the_draft_the_release_and_the_withdrawal(self) -> None:
        self.start()
        self.ok(self.save(self.claim(), frame("1")))
        self.end()
        draft = self.examples()
        self.restart()
        self.assertEqual(self.examples(), draft)
        first = self.ok(self.release(None, frame("2")))
        self.restart()
        self.assertEqual(self.ok(self.call(self.reading, "s1")), first)
        self.assertEqual(self.examples("?draft=1")["frames"], draft["frames"])
        gone = self.ok(self.withdraw(first["revision"]))
        self.restart()
        self.refused(self.call(self.reading, "s1"), 404, "lesson.not_found")
        self.assertEqual(self.examples(), gone)

    def test_a_lesson_taught_before_examples_were_kept_can_still_be_released(self) -> None:
        self.start()
        self.end()
        self.assertEqual({data["type"] for data in self.class_log()}, {"lesson.started", "lesson.ended"})
        self.restart()
        self.assertEqual(self.examples()["frames"], [])
        self.assertEqual(self.ok(self.release(None))["frames"], [])
        self.assertEqual(self.ok(self.call(self.reading, "s1"))["package"]["design"], DESIGN)

    def test_publishing_the_lesson_again_does_not_change_the_class_that_had_it(self) -> None:
        published = "/api/v1/teacher/lessons/published"
        status, body = self.post(published, {"design": TAUGHT, "aids": [AID], "replaces": None})
        self.assertEqual(status, 201, body)
        self.start()
        self.end()
        before = self.ok(self.release(None, frame("1")))
        later = {**TAUGHT, "title": "改过", "slides": TAUGHT["slides"][:1]}
        version = body["lesson"]["versionId"]
        self.assertEqual(self.post(published, {"design": later, "aids": [], "replaces": version})[0], 201)
        self.assertEqual(self.ok(self.call(self.reading, "s1")), before)
        self.assertEqual(self.examples(), before)

    def test_releasing_and_withdrawing_write_only_the_class_log(self) -> None:
        self.start()
        self.end()
        store = self.school.server.services.log.store
        self.school.server.services.log.add(f"principal/s1/lesson/{self.run_id}/web", {"mine": 1})

        def others() -> dict:
            return {log: store.head(log) for log in store.log_ids() if log != "class/c1/lessons"}

        before = others()
        first = self.ok(self.release(None, frame("1")))
        second = self.ok(self.release(first["revision"], frame("2")))
        self.ok(self.withdraw(second["revision"]))
        self.assertEqual(others(), before)

    def test_malformed_examples_are_refused_and_nothing_is_kept(self) -> None:
        self.start()
        presenter, written = self.claim(), len(self.class_log())
        good = frame("1")
        frames = [
            None, {}, "x", [None], [1], [[]], [{}], [{**good, "extra": 1}],
            [{**good, "slide": "three"}], [{**good, "slide": ["one"]}], [{**good, "slide": None}],
            [{**good, "beat": "b2"}], [{**good, "beat": ["b1"]}], [{**good, "beat": 0}],
            [{**good, "beat": "b1"}], [{"slide": "two", "beat": "b1", "parts": {}}],
            [{**good, "parts": None}], [{**good, "parts": []}], [good, good],
            *([{**good, "parts": {key: "x"}}] for key in (
                "", "/", "one", "one/", "one/code", "one/code/", "one//code", "one/other/code", "two/code/code",
                "one/notes", "one/writing", "one/code/writing", "one/code/notes",
                "place", "gaps", "exploration", "showcase", "one/exploration", "one/showcase",
            )),
        ]
        for value in frames:
            with self.subTest(frames=value):
                self.refused(self.post(f"{self.lesson}/examples", {"presenter": presenter, "frames": value}), 400, "lesson.invalid")
        for body in ([], None, {}, {"presenter": presenter}, {"frames": []}, {"presenter": 1, "frames": []},
                     {"presenter": " ", "frames": []}, {"presenter": presenter, "frames": [], "scopes": []}):
            with self.subTest(body=body):
                self.assertEqual(self.post(f"{self.lesson}/examples", [] if body is None else body)[0], 400)
        # 能过 JSON 却存不成 JSON 的值。
        for source in ("1e999", '"\\ud800"'):
            raw = json.dumps({"presenter": presenter, "frames": [good]}).replace('"1"', source)
            self.assertEqual(self.raw(f"{self.lesson}/examples", raw), 400, source)
        self.assertEqual(len(self.class_log()), written)
        self.end()
        fine = {"replaces": None, "frames": [], "scopes": []}
        bodies = [
            [], {}, {"replaces": None}, {"frames": [], "scopes": []}, {**fine, "extra": 1}, {**fine, "withdraw": True},
            {"replaces": None, "withdraw": False}, {"replaces": None, "withdraw": "yes"},
            {**fine, "frames": None}, {**fine, "frames": [{**good, "slide": "three"}]},
            *({**fine, "scopes": scopes} for scopes in (
                None, "one/code", [1], [["one/code"]], ["one"], ["one/other"], ["one/code", "one/code"],
            )),
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.refused(self.post(f"{self.lesson}/release", body), 400, "lesson.invalid")
        self.refused(self.post(f"{self.lesson}/release", {**fine, "replaces": 5}), 409, "lesson.conflict")
        self.assertEqual(self.released("s1"), [])

    def raw(self, path: str, body: str) -> int:
        from http.client import HTTPConnection

        connection = HTTPConnection("127.0.0.1", self.school.server.server_address[1], timeout=5)
        try:
            connection.request("POST", path, body.encode(), {
                "Authorization": "Bearer t1", "Content-Type": "application/json",
            })
            return connection.getresponse().status
        finally:
            connection.close()

    def test_a_whole_lesson_of_long_runs_is_saved_and_released_piece_by_piece(self) -> None:
        self.start()
        presenter = self.claim()
        long = [
            {**item, "parts": {**item["parts"], f"{item['slide']}/code/run": letter * 2_500_000}}
            for item, letter in ((frame("1"), "a"), (frame("2", beat="b1"), "b"), (frame("3", "two"), "c"))
        ]
        for item in long:
            self.ok(self.save(presenter, item))
        self.assertEqual(self.save(presenter, *long)[0], 413, "together they are more than one request carries")
        self.end()
        self.ok(self.release(None, frame("3+", "two")))
        self.assertEqual(self.ok(self.call(self.reading, "s1"))["frames"], [*long[:2], frame("3+", "two")])
        kept = sum(path.stat().st_size for path in (self.root / "lesson-demos").rglob("*") if path.is_file())
        self.assertLess(kept, 8_000_000, "a frame is kept once, not once for every save")

    def test_nothing_a_student_can_read_holds_the_teachers_own_words(self) -> None:
        self.start()
        presenter = self.claim()
        self.ok(self.post(f"/api/v1/live/{self.run_id}/view", {"presenter": presenter, "seq": 1, "parts": {
            "place": {"slide": "one"}, **frame("1")["parts"],
        }}))
        self.ok(self.save(presenter, frame("1")))
        self.assertIn(NOTES, json.dumps(self.ok(self.call(f"{self.lesson}/design", "t1")), ensure_ascii=False))
        stream = _Stream(self.school.base, f"/api/v1/live/{self.run_id}/events", "s1")
        self.addCleanup(stream.close)
        self.clean("stream", stream.next())
        self.sweep("in class")
        self.end()
        self.sweep("ended")
        first = self.ok(self.release(None, frame("2")))
        self.assertGreater(self.sweep("released"), 0)
        self.ok(self.withdraw(first["revision"]))
        self.sweep("withdrawn")

    def clean(self, where: str, answer: object) -> str:
        text = json.dumps(answer, ensure_ascii=False)
        for word in PRIVATE:
            self.assertNotIn(word, text, where)
        return text

    def sweep(self, when: str) -> int:
        """学生把每一条 GET 都问一遍；返回里面有几条带着这节课的示范。"""
        run = self.school.server.services.live.runs.get(self.run_id)
        params = {
            "run_id": self.run_id, "lesson_id": "for", "class_id": "c1", "student_id": "s1", "principal_id": "s1",
            "playground_id": "for", "version_id": run.private_version, "log_id": "class/c1/lessons",
            "record_id": "x", "batch_id": run.private_version, "index": "0", "draft_id": "x", "assignment_id": "x",
        }
        found = 0
        for router in self.school.server.routers:
            for entry in router._entries:
                template = "/" + "/".join(entry.pattern.segments)
                if "GET" not in entry.methods or template.endswith("/events"):
                    continue
                path = template.format_map({key: quote(value, safe="") for key, value in params.items()})
                for token in ("s1", "s3"):
                    status, body = self.call(path, token)
                    self.assertLess(status, 500, path)
                    text = self.clean(f"{when}: {path} as {token}", body)
                    if '"frames"' in text:
                        self.assertEqual(token, "s1")
                        found += 1
        return found


if __name__ == "__main__":
    unittest.main()
