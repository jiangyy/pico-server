"""DSH 服务的客户端：每一次模型调用先放行再记账；人走了就停。"""

from __future__ import annotations

import json
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from picopg.server.domains.ai.budget import AiBudget, AiLimited
from picopg.server.domains.ai.model import ClientGone, CourseAiError, DshModel, client_gone

ASK = [{"role": "system", "content": "诊断"}, {"role": "user", "content": "x" * 300}]
TASK = {"system": "助教", "messages": [{"role": "user", "content": "q"}], "tools": [], "steps": 12, "thinking": "off"}


class FakeDsh:
    """本机的假 DSH 服务：记下请求，照 answers 与 lines 回；lines 写完后 hold 住连接。"""

    def __init__(self) -> None:
        self.asked: list[tuple[str, dict]] = []
        self.answer: dict[str, object] = {"text": "好", "tokens": 15, "model": "m"}
        self.lines: list[dict | None] = []
        self.hold = False
        self.left = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.asked.append((self.path, body))
                if self.path != "/turn":
                    status = 410 if body.get("key") == "late" else 200
                    reply = json.dumps(fake.answer).encode()
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(reply)))
                    self.end_headers()
                    self.wfile.write(reply)
                    return
                self.send_response(200)
                self.end_headers()
                try:
                    for line in fake.lines:
                        self.wfile.write((b"" if line is None else json.dumps(line).encode()) + b"\n")
                        self.wfile.flush()
                    while fake.hold:
                        self.wfile.write(b"\n")
                        self.wfile.flush()
                        fake.left.wait(0.01)
                except OSError:
                    fake.left.set()

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.hold = False
        self.server.shutdown()
        self.server.server_close()


def step(number: int) -> dict[str, object]:
    return {"type": "step", "step": number, "key": f"k{number}"}


def said(number: int, tokens: int = 15) -> dict[str, object]:
    return {"type": "said", "step": number, "text": "好", "calls": [], "tokens": tokens}


class DshModelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dsh = FakeDsh()
        self.addCleanup(self.dsh.close)

    def test_an_answer_sends_the_system_prompt_apart_and_is_charged_once(self) -> None:
        budget = AiBudget(per_hour=1)
        model = DshModel(self.dsh.url, budget)
        self.assertEqual((model.answer(ASK, thinking="high"), model.answered), ("好", "m"))
        self.assertEqual(self.dsh.asked, [("/answer", {"system": "诊断", "messages": ASK[1:], "thinking": "high"})])
        self.assertEqual(budget.tokens, 15)
        with self.assertRaises(AiLimited):
            model.answer(ASK, thinking="high")
        self.assertEqual(len(self.dsh.asked), 1, "a refused call never reaches the model")

    def test_a_blank_answer_is_a_failure_but_still_paid_for(self) -> None:
        budget = AiBudget()
        self.dsh.answer = {"text": " ", "tokens": 0, "model": "m"}
        with self.assertRaises(CourseAiError):
            DshModel(self.dsh.url, budget).answer(ASK, thinking="off")
        self.assertGreaterEqual(budget.tokens, 100, "without usage the characters are counted")
        with self.assertRaises(CourseAiError):
            DshModel("http://127.0.0.1:9").answer(ASK, thinking="off")

    def test_every_step_of_a_turn_is_admitted_before_the_browser_hears_of_it(self) -> None:
        budget = AiBudget(per_hour=2)
        self.dsh.lines = [step(1), None, {"type": "text", "text": "好"}, said(1), step(2), said(2), step(3)]
        self.dsh.hold = True
        seen = []
        with self.assertRaises(AiLimited), closing(DshModel(self.dsh.url, budget).turn(TASK)) as frames:
            for frame in frames:
                seen.append(frame)
        self.assertEqual(seen, self.dsh.lines[:-1])
        self.assertEqual(budget.tokens, 30)
        self.assertTrue(self.dsh.left.wait(5), "the refused turn is hung up on")

    def test_a_retried_request_counts_again_and_can_be_refused(self) -> None:
        budget = AiBudget(per_hour=2)
        retry = {"type": "retry", "step": 1}
        self.dsh.lines = [step(1), {"type": "text", "text": "说" * 300}, retry, said(1)]
        with closing(DshModel(self.dsh.url, budget).turn(TASK)) as frames:
            self.assertEqual(list(frames), self.dsh.lines)
        self.assertGreaterEqual(budget.tokens, 115, "the broken attempt is estimated, the answer is as reported")
        with self.assertRaises(AiLimited), closing(DshModel(self.dsh.url, budget).turn(TASK)) as frames:
            list(frames)

    def test_a_step_cut_short_is_estimated(self) -> None:
        budget = AiBudget()
        self.dsh.lines = [step(1), {"type": "text", "text": "说" * 300}]
        with closing(DshModel(self.dsh.url, budget).turn(TASK)) as frames:
            self.assertEqual(len(list(frames)), 2)
        self.assertGreaterEqual(budget.tokens, 100)

    def test_when_the_student_is_gone_the_turn_is_hung_up_on(self) -> None:
        self.dsh.lines, self.dsh.hold = [step(1)], True
        checks: list[int] = []
        token = client_gone.set(lambda: checks.append(1) or len(checks) > 3)  # type: ignore[func-returns-value]
        try:
            with self.assertRaises(ClientGone), closing(DshModel(self.dsh.url).turn(TASK)) as frames:
                list(frames)
            with self.assertRaises(ClientGone):
                DshModel(self.dsh.url).answer(ASK, thinking="off")
        finally:
            client_gone.reset(token)
        self.assertTrue(self.dsh.left.wait(5))

    def test_a_reply_to_an_ended_turn_is_told_apart_from_a_failure(self) -> None:
        model = DshModel(self.dsh.url)
        self.assertTrue(model.reply("k", {"content": "{}"}))
        self.assertEqual(self.dsh.asked[-1], ("/reply", {"key": "k", "reply": {"content": "{}"}}))
        self.assertFalse(model.reply("late", {}))


if __name__ == "__main__":
    unittest.main()
