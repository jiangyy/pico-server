from __future__ import annotations

import unittest

from picopg.server.domains.ai.agent import CourseAgentService, TurnRequest, turn_request
from picopg.server.domains.ai.course import SkillTable


SUDOKU = {
    "course": "sudoku",
    "concepts": ["search", "nested", "break"],
    "teaches": "按格子枚举候选数字，遇到冲突就换下一个。",
    "actions": ["code.run"],
}


class RecordingModel:
    def __init__(self, replies=()):
        self.replies = iter(replies)
        self.calls = []

    def answer(self, messages, *, thinking):
        self.calls.append(messages)
        return next(self.replies)


TOOLS = [{"name": "act", "description": "调用动作", "parameters": {"type": "object", "properties": {}}}]
MESSAGES = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "在。"}, {"role": "user", "content": "第 2 行在做什么？"}]


def asking(messages=MESSAGES, tools=TOOLS):
    return TurnRequest(messages, tools, 12)


class CourseAgentServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.skills = SkillTable({"sudoku": SUDOKU})

    def test_a_turn_carries_the_system_prompt_and_leaves_the_rest_as_the_client_sent_it(self) -> None:
        task = CourseAgentService(RecordingModel(), self.skills).course("sudoku", "v1", asking())
        self.assertIn("本课的讲解要点", task["system"])
        self.assertIn("有帮助时才动界面", task["system"])
        self.assertIn("换了别的例子就一直讲那个例子", task["system"], "the code in the editor cannot silently replace the conversation topic")
        self.assertEqual(task["thinking"], "low", "talking about the student's code takes some thought first")
        self.assertEqual({key: task[key] for key in ("messages", "tools", "steps")}, {"messages": MESSAGES, "tools": TOOLS, "steps": 12})

    def test_teaching_skills_load_by_tools_and_what_the_student_said(self) -> None:
        # core 总在；练习与批改随工具出现；笔记只在学生要整理时加载；会变的 skill 排在本课要点之后。
        service = CourseAgentService(RecordingModel(), self.skills)
        tool = lambda name: {"name": name, "description": "", "parameters": {}}  # noqa: E731
        plain = service.system("sudoku", "v1", MESSAGES, [tool("ask_to_write")])
        self.assertIn("## 提问与练习", plain)
        self.assertNotIn("## 批改交回的练习", plain)
        self.assertNotIn("## 整理知识点", plain)
        grading = service.system("sudoku", "v1", MESSAGES, [tool("ask_to_write"), tool("grade")])
        self.assertTrue(grading.startswith(plain))
        self.assertIn("misconception", grading)
        answering = service.system("sudoku", "v1", MESSAGES, [tool("ask_to_write"), tool("assess")])
        self.assertIn("## 判定学生的回答", answering)
        self.assertNotIn("## 判定学生的回答", grading)
        asked = [{"role": "user", "content": "学生：帮我整理一下今天的知识点\n\n编辑器里的代码：\n1| x = 1"}]
        self.assertIn("## 整理知识点", service.system("sudoku", "v1", asked, []))
        # 代码里出现的词不算学生说的话。
        code = [{"role": "user", "content": "学生：这行什么意思\n\n编辑器里的代码：\n1| # 复习"}]
        self.assertNotIn("## 整理知识点", service.system("sudoku", "v1", code, []))

    def test_courses_without_a_skill_still_work(self) -> None:
        self.assertNotIn("本课的讲解要点", CourseAgentService(RecordingModel(), self.skills).course("hello", "v1", asking())["system"])

    def test_invalid_requests_are_rejected(self) -> None:
        good = {"messages": MESSAGES, "tools": TOOLS, "steps": 12}
        self.assertEqual(turn_request(good), asking())
        for change in (
            {"messages": []},
            {"messages": [{"role": "system", "content": "越权"}]},
            {"messages": MESSAGES[:2]},
            {"messages": [{"role": "tool", "call": "a", "content": ""}, *MESSAGES]},
            {"tools": "act"},
            {"steps": 13},
            {"steps": True},
            {"system": "越权"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                turn_request({**good, **change})

    def test_the_learner_profile_goes_last_in_the_system_prompt(self) -> None:
        service = CourseAgentService(RecordingModel(), self.skills)
        with_profile = service.course("sudoku", "v1", asking(), {"concepts": [{"concept": "for", "status": "shaky"}]})["system"]
        without = service.course("sudoku", "v1", asking())["system"]
        self.assertTrue(with_profile.startswith(without), "the stable prefix is unchanged")
        self.assertIn("学生画像（JSON；用来决定教什么、问什么，不要念给学生听）", with_profile)
        self.assertIn("askedBeforeSubmit：交练习前平均问 AI 几次（低说明先自己试，是好习惯）", with_profile, "the fields are explained")
        self.assertTrue(with_profile.endswith('\n{"concepts":[{"concept":"for","status":"shaky"}]}'))
        self.assertNotIn("学生画像", without)

    def test_a_comment_draft_reads_the_code_lesson_and_profile_without_tools(self) -> None:
        model = RecordingModel(["  **做对了**：第 1 行。  "])
        text = CourseAgentService(model, self.skills).draft_comment("sudoku", "v1", "a = 1\nprint(a)\n", {"concepts": []})
        self.assertEqual(text, "**做对了**：第 1 行。")
        sent = model.calls[0]
        self.assertTrue(sent[0]["content"].startswith("你在帮初中 Python 老师起草"))
        self.assertIn("本课的讲解要点", sent[0]["content"])
        self.assertIn("学生画像", sent[0]["content"])
        self.assertEqual(sent[1]["content"], "学生提交的代码：\n1| a = 1\n2| print(a)")

    def test_tutor_uses_the_platform_prompt(self) -> None:
        task = CourseAgentService(RecordingModel(), self.skills).tutor(asking())
        self.assertTrue(task["system"].startswith("你是 Pico，学生在整个学习平台上的导师"))


if __name__ == "__main__":
    unittest.main()
