from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from picopg.server.ai.course import CourseSkills
from picopg.server.ai.model import CourseAiError, Thinking, TurnModel
from picopg.server.common.validation import is_int


class CourseAgent(Protocol):
    """course 与 tutor 给出一轮要交给模型的事，由 model 去跑；工具在学生的浏览器里执行。"""

    model: TurnModel

    def course(self, playground_id: str, version_id: str, request: TurnRequest, learner: dict[str, object] | None = None) -> dict[str, object]: ...

    def tutor(self, request: TurnRequest, learner: dict[str, object] | None = None) -> dict[str, object]: ...

    def draft_comment(self, playground_id: str, version_id: str, source: str, learner: dict[str, object] | None = None) -> str: ...


@dataclass(frozen=True)
class TurnRequest:
    #: 以前几轮的话，最后一条是学生这次说的。
    messages: list[dict[str, object]]
    tools: list[dict[str, object]]
    steps: int


MAX_STEPS = 12
MAX_MESSAGES = 240
MAX_CONTENT = 60_000
MAX_TOOLS = 16
MAX_TOOL_BYTES = 32_000
TEACHING = Path(__file__).with_name("teaching")


@dataclass(frozen=True)
class TeachingSkill:
    """teaching/<序号>-<名字>.md：头部 when 决定何时加载——always、tool <工具名>、ask <学生原话的正则>。"""

    name: str
    when: str
    body: str

    def applies(self, tools: set[str], said: str) -> bool:
        kind, _, value = self.when.partition(" ")
        if kind == "always":
            return True
        if kind == "tool":
            return value in tools
        return kind == "ask" and re.search(value, said) is not None


def load_teaching(root: Path = TEACHING) -> list[TeachingSkill]:
    """按文件名的序号排列：不随本轮变化的在前；未匹配的 skill 不占 token。启动时读一次，写坏的文件报出文件名与原因。"""
    skills = []
    for path in sorted(root.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\n---\n" not in text:
            raise ValueError(f"teaching/{path.name}: needs a --- header with a when: line")
        head, body = text.removeprefix("---\n").split("\n---\n", 1)
        fields = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
        when = fields.get("when", "")
        kind, _, value = when.partition(" ")
        if kind not in ("always", "tool", "ask") or (kind != "always" and not value):
            raise ValueError(f"teaching/{path.name}: when must be 'always', 'tool <name>' or 'ask <pattern>', got {when!r}")
        if kind == "ask":
            try:
                re.compile(value)
            except re.error as error:
                raise ValueError(f"teaching/{path.name}: ask pattern is invalid: {error}") from None
        skills.append(TeachingSkill(path.stem.split("-", 1)[-1], when, body.strip()))
    return skills


class CourseAgentService:
    """对话与工具由客户端带来（工具在学生的会话里执行），这里只加系统提示与课程 skill。"""

    TUTOR = """你是 Pico，学生在整个学习平台上的导师，面对的是初中生。你看得到这个学生的全部课程、打开过的课、提交与老师的批注，以及知识地图。
你负责：接下来学什么、学得怎么样、老师的批注说了什么、某门课练什么。具体某一行代码的问题，请学生打开那门课问课程里的 AI。

怎么做：
- 只根据用户消息里的学习数据说话，不要编造课程、提交或批注。
- 先用话把问题答完整，按钮只是补充。大多数回答不需要按钮：问学得怎么样、评语说了什么、某个概念是什么时，直接用话回答，不要调用 offer。
- 只有学生问接下来学什么、或明确想去某门课时，才用 offer 放上「打开」或「回到」这门课的按钮，按钮最多 3 个。
- 问学得怎么样时，根据提交、完成与批注说出具体进展：做得好的地方、还要加强的一个点、下一步可以怎么练。
- 学生想学某个知识点时，先用两三句话和一个小例子讲清它是什么、为什么有用，再用 search_lessons 找讲它的那一步（工具存在时），用 offer 的 lecture 按钮带过去，lecture 与 step 照搬搜索结果；搜不到就如实说现有课程没讲到。
- 解释老师的批注时引用学习数据里的批注原文与它批在第几行，不要只说条数；可以用 offer 的 review 按钮打开那一次提交，让他对着当时的代码看，submissionId 照搬学习数据。
- 用 ask 把问题转给课程里的 AI 时，那边看不到你们的对话：question 写成自包含的一段，说清你看到他难在哪、建议在课里验证什么、为什么来这门课。
- 系统提示最后有学生画像时，问学得怎么样、接下来学什么，都以它为据：先说 shaky 的概念和反复出现的误区，再说 due 里该复习的、open 里没做完的练习；用概念的中文名，不说 id 和状态值。
- 说清楚为止，一般 3 到 8 句：具体、鼓励，可以用 Markdown。"""

    DRAFT = """你在帮初中 Python 老师起草一条对学生作业提交的评语，老师会改过再发给学生。
你看不到运行结果，只能读代码；拿不准的地方用「可以运行看看……」提醒，不要断言。
评语是纯文本，学生看到的就是你写的字：不用 Markdown 记号（不要 **、`、#），每项单独一行，总共不超过 120 字，只输出评语正文：
做对了：具体到哪一行、哪个想法。
问题：哪一行、为什么；没有明显问题就写一个可以改进的地方。
怎么改：给方向或提示，不给完整答案。
最后一行是一句简短的鼓励。
附有学生画像时，留意本次代码是否又出现画像里的误区或不牢的概念，有就点出来。"""

    def __init__(self, model: TurnModel, skills: CourseSkills, teaching: list[TeachingSkill] | None = None) -> None:
        self.model = model
        self.skills = skills
        self.teaching = load_teaching() if teaching is None else teaching

    def course(self, playground_id: str, version_id: str, request: TurnRequest, learner: dict[str, object] | None = None) -> dict[str, object]:
        return _task(self.system(playground_id, version_id, request.messages, request.tools) + _learner(learner), request, "low")

    def tutor(self, request: TurnRequest, learner: dict[str, object] | None = None) -> dict[str, object]:
        return _task(self.TUTOR + _learner(learner), request, "off")

    def system(
        self, playground_id: str, version_id: str,
        messages: list[dict[str, object]], tools: list[dict[str, object]],
    ) -> str:
        """稳定的部分在前（core、本课要点），随本轮变化的 skill 在后，模型服务的前缀缓存才命中。"""
        names = {str(tool["name"]) for tool in tools}
        said = _said(messages)
        matched = [skill for skill in self.teaching if skill.applies(names, said)]
        parts = [skill.body for skill in matched if skill.when == "always"]
        course = self._skill(playground_id, version_id)
        if course is not None:
            parts.append("本课的讲解要点（JSON）：\n" + json.dumps(course, ensure_ascii=False, separators=(",", ":")))
        parts += [skill.body for skill in matched if skill.when != "always"]
        return "\n\n".join(parts)

    def draft_comment(self, playground_id: str, version_id: str, source: str, learner: dict[str, object] | None = None) -> str:
        """老师批改时的草稿：不带工具，一步写完。"""
        system = self.DRAFT
        course = self._skill(playground_id, version_id)
        if course is not None:
            system += "\n\n本课的讲解要点（JSON）：\n" + json.dumps(course, ensure_ascii=False, separators=(",", ":"))
        numbered = "\n".join(f"{index}| {line}" for index, line in enumerate(source.splitlines()[:400], 1))
        chat = [{"role": "system", "content": system + _learner(learner)}, {"role": "user", "content": f"学生提交的代码：\n{numbered}"}]
        return self.model.answer(chat, thinking="low").strip()

    def _skill(self, playground_id: str, version_id: str) -> dict[str, object] | None:
        try:
            skill = self.skills.read(playground_id, version_id)
        except CourseAiError:
            return None
        # 课程元数据（是否交作业）不是教学内容，不进提示词。
        return {key: value for key, value in skill.items() if key not in ("actions", "course", "requiresSubmission")}


def _task(system: str, request: TurnRequest, thinking: Thinking) -> dict[str, object]:
    """讲学生的代码要先推理一点：不推理时快一倍，但常把哪一行写了什么、执行过什么说错。"""
    return {"system": system, "messages": request.messages, "tools": request.tools, "steps": request.steps, "thinking": thinking}


def _learner(learner: dict[str, object] | None) -> str:
    """画像随学生的新证据变化，放在系统提示的最后，前面的部分仍能命中前缀缓存。"""
    if not learner:
        return ""
    return (
        "\n\n学生画像（JSON；用来决定教什么、问什么，不要念给学生听）。"
        "status：shaky 不牢、learning 在学、solid 掌握（经课程判定独立做对，且晚于最近一次卡点；你和其他 AI 的判定不会让它变成 solid）；misconceptions：反复出现的误区；open：没做完的练习；due：该复习的概念；"
        "state：met 碰到过、taught 教过、independent 独立用对过：在助教没教过它的题里做对，且晚于最近一次卡点（这个概念在编程过程上的状态）；"
        "taught：在哪门课教过他、怎么教的、最后是照提示改对的还是自己解开的；anchor：他第一次学会这个概念的那门课，打比方时用；"
        "unfinished：没做完的题；"
        "habits.askedBeforeSubmit：交练习前平均问 AI 几次（低说明先自己试，是好习惯）；habits.attemptsToPass：平均第几次交才通过。\n"
        + json.dumps(learner, ensure_ascii=False, separators=(",", ":"))
    )


def _said(messages: list[dict[str, object]]) -> str:
    """学生最近一次说的话：用户消息的第一段（其后是客户端附上的代码与快照）。"""
    for message in reversed(messages):
        if message["role"] == "user":
            return str(message["content"]).split("\n\n", 1)[0]
    return ""


def turn_request(value: object) -> TurnRequest:
    if not isinstance(value, dict) or set(value) != {"messages", "tools", "steps"}:
        raise ValueError("input must contain messages, tools and steps")
    messages, tools, steps = value["messages"], value["tools"], value["steps"]
    if not isinstance(messages, list) or not 1 <= len(messages) <= MAX_MESSAGES or not all(_is_message(item) for item in messages) or messages[-1]["role"] != "user":
        raise ValueError("messages must be what the student and the AI said, ending with the student")
    if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
        raise ValueError("tools are invalid")
    if not is_int(steps) or not 1 <= steps <= MAX_STEPS:
        raise ValueError(f"steps must be between 1 and {MAX_STEPS}")
    return TurnRequest(messages, [_tool(item) for item in tools], steps)


def _is_message(value: object) -> bool:
    return (isinstance(value, dict) and set(value) == {"role", "content"} and value["role"] in ("user", "assistant")
            and isinstance(value["content"], str) and len(value["content"]) <= MAX_CONTENT)


def _tool(value: object) -> dict[str, object]:
    if (not isinstance(value, dict) or set(value) != {"name", "description", "parameters"}
            or not _name(value["name"]) or not isinstance(value["description"], str)
            or not isinstance(value["parameters"], dict)):
        raise ValueError("tool is invalid")
    if len(json.dumps(value, ensure_ascii=False)) > MAX_TOOL_BYTES:
        raise ValueError("tool is too large")
    return value


def _name(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", value) is not None
