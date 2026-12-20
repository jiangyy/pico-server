from __future__ import annotations

from dataclasses import replace
import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from picopg.server.domains.ai.prompt import AiServices
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.domains.ai.access import AiAccess
from picopg.server.domains.ai.agent import CourseAgentService, TurnRequest
from picopg.server.domains.ai.budget import AiBudget
from picopg.server.domains.ai.course import SkillTable
from picopg.server.domains.ai.model import DshModel
from picopg.server.domains.ai.prompt import ANSWERS, TURNS, ai_request
from picopg.server.bootstrap.app import PicoPGHttpServer
from picopg.server.domains.auth.model import PrincipalSession
from tests.test_ai_model import FakeDsh, said, step

COURSE = {"playgroundId": "hanoi", "versionId": "v1"}
THREAD = [{"role": "user", "content": "第 1 次尝试"}]
MESSAGES = [{"role": "user", "content": "为什么不对"}]
TOOL = {"name": "read", "description": "读事实", "parameters": {"type": "object"}}
TURN = {"messages": MESSAGES, "tools": [TOOL], "steps": 12}


class FakeFollow:
    def follow(self, playground_id, version_id, request, learner=None):
        return {"doing": f"{playground_id}:{version_id}:{len(request['thread'])}"}


class FakeHint:
    def hint(self, playground_id, version_id, evidence, focus, learner=None):
        return {"reason": f"{evidence}:{focus}", "problems": []}


class RequestTest(unittest.TestCase):
    def test_every_prompt_is_named_by_its_teacher_and_purpose(self) -> None:
        self.assertEqual((sorted(ANSWERS), sorted(TURNS)), (["coach.debrief", "coach.diagnose", "coach.follow", "coach.hint", "python.ask", "python.media"], ["coach.agent", "course.agent", "pico.tutor"]))

    def test_the_envelope_and_the_input_are_both_checked(self) -> None:
        name, _, course, parsed = ai_request(ANSWERS, {"prompt": "coach.follow", "course": COURSE, "input": {"reference": None, "thread": THREAD}})
        self.assertEqual((name, course.playground_id, parsed["thread"]), ("coach.follow", "hanoi", THREAD))  # type: ignore[union-attr, index]
        for body in (
            {"prompt": "coach.follow", "course": COURSE},
            {"prompt": "coach.unknown", "course": COURSE, "input": {}},
            {"prompt": "course.agent", "course": COURSE, "input": TURN},
            {"prompt": "coach.follow", "course": None, "input": {"reference": None, "thread": THREAD}},
            {"prompt": "coach.follow", "course": {**COURSE, "versionId": ""}, "input": {"reference": None, "thread": THREAD}},
            {"prompt": "coach.follow", "course": COURSE, "input": {"reference": None, "thread": []}},
            {"prompt": "coach.hint", "course": COURSE, "input": {"evidence": "x"}},
        ):
            with self.assertRaises(ValueError):
                ai_request(ANSWERS, body)

    def test_the_tutor_works_outside_any_course(self) -> None:
        _, _, course, parsed = ai_request(TURNS, {"prompt": "pico.tutor", "course": None, "input": TURN})
        self.assertEqual((course, parsed), (None, TurnRequest(MESSAGES, [TOOL], 12)))


class RouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.dsh = FakeDsh()
        self.addCleanup(self.dsh.close)
        self.budget = AiBudget(per_hour=2)
        session = PrincipalSession.create("student", "device", "student-token", {}, ["playgrounds"])
        self.server = PicoPGHttpServer(
            ("127.0.0.1", 0), FileReplicaLogStore(root / "replica"), "operator-token", root / "packages",
            principal_sessions=[session], ai_access=AiAccess(["student"]),
            ai_services=AiServices(course_follow=FakeFollow(), course_hint=FakeHint(), course_agent=CourseAgentService(DshModel(self.dsh.url, self.budget), SkillTable({}))),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temporary.cleanup()

    def post(self, value, token="student-token", path="answer"):
        connection = http.client.HTTPConnection(*self.server.server_address)
        try:
            connection.request("POST", f"/api/v1/ai/{path}", json.dumps(value).encode(),
                               {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, response.read().decode()
        finally:
            connection.close()

    def test_program_uses_foreground_answer_and_cannot_select_assignment_scope(self):
        request = {"prompt": "python.ask", "course": None, "input": "南京"}
        self.assertEqual(self.post(request, token="wrong")[0], 401)
        self.assertEqual(self.post(dict(request, course=COURSE))[0], 400)
        self.assertEqual(self.post(dict(request, input="x"*4097))[0], 400)
        status, body = self.post(request)
        self.assertEqual((status, json.loads(body)), (200, {"value": {"text": "好"}}))
        path, task = self.dsh.asked[0]
        self.assertEqual((path, task["messages"]), ("/ask", [{"role": "user", "content": "南京"}]))

    def test_media_uses_the_same_access_and_budget_as_text(self):
        task = {"operation": "draw", "prompt": "sun"}
        request = {"prompt": "python.media", "input": task, "course": None}
        self.assertEqual(self.post(request, token="bad")[0], 401)
        self.assertEqual(self.post(dict(request, course=COURSE))[0], 400)
        self.assertEqual(self.post(dict(request, input=dict(task, operation="describe")))[0], 400)
        self.dsh.answer = {"data": "AA==", "tokens": 17}
        status, body = self.post(request)
        self.assertEqual((status, json.loads(body)), (200, {"value": {"data": "AA=="}}))
        self.assertEqual(self.dsh.asked, [("/media", task)])
        self.assertEqual(self.post({"prompt": "python.ask", "course": None, "input": "x"})[0], 502)
        self.assertEqual(self.post(request)[0], 429)

    def test_a_written_answer_comes_back_as_the_value(self) -> None:
        status, body = self.post({"prompt": "coach.follow", "course": COURSE, "input": {"reference": None, "thread": THREAD}})
        self.assertEqual((status, json.loads(body)), (200, {"value": {"doing": "hanoi:v1:1"}}))
        status, body = self.post({"prompt": "coach.hint", "course": COURSE, "input": {"evidence": "e", "focus": "hanoi"}})
        self.assertEqual(json.loads(body)["value"], {"reason": "e:hanoi", "problems": []})

    def turn(self, prompt="course.agent", course=COURSE):
        status, body = self.post({"prompt": prompt, "course": course, "input": TURN}, path="turn")
        return status, [json.loads(line) for line in body.splitlines() if line]

    def test_a_turn_relays_frames_and_the_server_writes_the_system_prompt(self) -> None:
        self.dsh.lines = [step(1), None, {"type": "text", "text": "好"}, said(1)]
        self.assertEqual(self.turn(), (200, [line for line in self.dsh.lines if line is not None]))
        path, task = self.dsh.asked[-1]
        self.assertEqual((path, task["messages"], task["tools"], task["steps"]), ("/turn", MESSAGES, [TOOL], 12))
        # 画像按提问的学生算：课程里只给本课相关的部分，导师拿到全部与到期复习。
        self.assertIn("\"unfinished\"", task["system"])
        self.turn("pico.tutor", None)
        self.assertTrue(self.dsh.asked[-1][1]["system"].startswith("你是 Pico"))
        self.assertIn("\"version\":1", self.dsh.asked[-1][1]["system"])

    def test_the_budget_and_the_assignment_are_checked_again_before_every_step(self) -> None:
        self.dsh.lines = [step(1), said(1), step(2), said(2), step(3), said(3)]
        status, frames = self.turn()
        self.assertEqual((status, frames[:-1]), (200, self.dsh.lines[:4]))
        self.assertEqual(frames[-1], {"type": "failed", "message": "AI request limit reached; try again later"})
        self.budget.per_hour = 100

        class Closing:
            """老师在这一轮想第二步之前收回了 AI。"""

            title, asked = "作业一", 0

            def without_ai(self, _principal, _course):
                self.asked += 1
                return self if self.asked > 2 else None

        self.server.mount(replace(self.server.services, assignments=Closing()))
        _, frames = self.turn()
        self.assertEqual(frames, [*self.dsh.lines[:2], {"type": "failed", "message": "做「作业一」时不能用 AI"}])
        self.assertEqual(self.turn()[0], 403)

    def test_a_reply_goes_back_to_the_turn_that_asked(self) -> None:
        reply = {"key": "k1", "reply": {"notes": ["x 变成 2"]}}
        self.assertEqual(self.post(reply, path="reply")[0], 200)
        self.assertEqual(self.dsh.asked[-1], ("/reply", reply))
        self.assertEqual(self.post({**reply, "key": "late"}, path="reply")[0], 410)
        self.assertEqual(self.post(reply, token="wrong", path="reply")[0], 401)
        for bad in ({"notes": "x"}, {"content": 3}, {"system": "越权"}):
            self.assertEqual(self.post({"key": "k1", "reply": bad}, path="reply")[0], 400)

    def test_refusals(self) -> None:
        follow = {"prompt": "coach.follow", "course": COURSE, "input": {"reference": None, "thread": THREAD}}
        self.assertEqual(self.post(follow, token="wrong")[0], 401)
        self.assertEqual(self.post({**follow, "prompt": "nope"})[0], 400)
        self.assertEqual(self.post({"prompt": "coach.debrief", "course": COURSE, "input": {"source": "x", "facts": "y"}})[0], 503)

    def test_background_coach_leaves_reserved_quota_for_the_student_to_ask(self) -> None:
        from picopg.server.domains.ai.budget import AiBudget, AiLimited, current_background, current_principal

        budget = AiBudget(per_hour=3)
        self.assertEqual(budget.background_per_hour, 2)
        p = current_principal.set("student")
        b = current_background.set(True)
        try:
            budget.charge()
            budget.charge()
            with self.assertRaises(AiLimited):
                budget.charge()
            current_background.set(False)
            budget.charge()
            with self.assertRaises(AiLimited):
                budget.charge()
        finally:
            current_background.reset(b)
            current_principal.reset(p)


if __name__ == "__main__":
    unittest.main()
