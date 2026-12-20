"""离线评测入口：learn-python 的 scripts/coach 按这个命令行调用，和产品里是同一份服务。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_ai_model import FakeDsh

SOURCE = Path(__file__).parents[1] / "src"
REQUEST = {"evidence": "第 1 行写错了", "reference": None, "deleted": [], "rejected": []}


class EvaluateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dsh = FakeDsh()
        self.addCleanup(self.dsh.close)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.skill = Path(directory.name) / "skill.json"
        self.skill.write_text(json.dumps({"course": "hanoi", "concepts": ["recursion"]}), encoding="utf-8")

    def run_it(self, *arguments: str, url: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("PICOPG_")}
        env["PYTHONPATH"] = str(SOURCE)
        if url is not None:
            env["PICOPG_AI_URL"] = url
        return subprocess.run(
            [sys.executable, "-m", "picopg.server.bootstrap.evaluate", *arguments],
            input=json.dumps(REQUEST), env=env, capture_output=True, text=True, timeout=30,
        )

    def test_it_answers_with_the_service_and_names_the_model(self) -> None:
        proposal = {"patch": [{"line": 1, "old": "a", "text": "b"}], "concept": "recursion", "note": "递归"}
        self.dsh.answer = {"text": json.dumps(proposal), "tokens": 3, "model": "deepseek"}
        done = self.run_it("diagnose", str(self.skill), url=self.dsh.url)
        self.assertEqual(done.returncode, 0, done.stderr)
        reply = json.loads(done.stdout)
        self.assertEqual((reply["patch"], reply["model"]), (proposal["patch"], "deepseek"))

    def test_a_missing_model_or_unknown_service_is_said_plainly(self) -> None:
        self.assertIn("PICOPG_AI_URL", self.run_it("diagnose", str(self.skill)).stderr)
        unknown = self.run_it("nothing", str(self.skill), url=self.dsh.url)
        self.assertNotEqual(unknown.returncode, 0)
        self.assertIn("nothing", unknown.stderr)


if __name__ == "__main__":
    unittest.main()
