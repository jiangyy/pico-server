from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from picopg.server.ai.course import CourseSkills
from picopg.server.ai.model import CourseAiError, ToolModel
from picopg.server.common.validation import is_int


class CourseAgent(Protocol):
    def step(
        self, playground_id: str, version_id: str,
        messages: list[dict[str, object]], tools: list[dict[str, object]],
        on_text: Callable[[str], None] | None = None, learner: dict[str, object] | None = None,
    ) -> dict[str, object]: ...

    def tutor(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]],
        on_text: Callable[[str], None] | None = None, learner: dict[str, object] | None = None,
    ) -> dict[str, object]: ...

    def draft_comment(self, playground_id: str, version_id: str, source: str, learner: dict[str, object] | None = None) -> str: ...

    def author(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]], on_text: Callable[[str], None] | None = None,
    ) -> dict[str, object]: ...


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
    """无状态的一步：对话与工具由客户端带来（工具在学生的会话里执行），这里只加系统提示与课程 skill 并调用模型。"""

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

    AUTHOR = """你在 Pico 的备课工具里帮中小学信息课老师改一节课的设计。老师用中文说要改什么，你用工具读课、提修改；老师预览后自己决定应用不应用，你不会直接改课件。

怎么做：
- 用户消息末尾的上下文是结构化的 JSON：哪节课、哪一版（version）、老师此刻在哪一页哪个阶段、选中了哪件教具、这次能改的范围（scope）。以它为准，不要猜。
- 只读完成这件事需要的部分：lesson 看全课概要，slide、beat、object 看细节，library 查教具和活动模板。不要把整节课、整个教具库都读一遍。
- 范围是 object、beat、slide 时只改那里，除非老师明说；不要动老师没提到的内容，也不要删掉已有的教学内容。
- 用已有的教具、设定、阶段、关系、联动和活动模板来做；要改代码或文字，就改对应教具的设定。教具种类和设定的名字、形状以 library、object 查到的为准，不要猜。
- 先 check；它报错就照报错查清楚再改，同样的错不要原样再交。一次没通过不是做不到。通过以后 propose，一轮只提一次。note 用老师的话说改了什么、到哪一页哪一阶段看。
- 交了提议，用一两句话回复老师就结束。
- 做不到的（要写新的教具代码、库里没有合适的教具、要求说不清）不要硬改，也不要提交：用一两句话说明为什么，或问清楚。
- 回复不用 Markdown 标题，不说工具名、id 和 JSON。"""

    def __init__(self, model: ToolModel, skills: CourseSkills, teaching: list[TeachingSkill] | None = None) -> None:
        self.model = model
        self.skills = skills
        self.teaching = load_teaching() if teaching is None else teaching

    def step(
        self, playground_id: str, version_id: str,
        messages: list[dict[str, object]], tools: list[dict[str, object]],
        on_text: Callable[[str], None] | None = None, learner: dict[str, object] | None = None,
    ) -> dict[str, object]:
        system = self.system(playground_id, version_id, messages, tools) + _learner(learner)
        chat = [{"role": "system", "content": system}, *(_chat_message(message) for message in messages)]
        reply = self.model.step(chat, [{"type": "function", "function": tool} for tool in tools], _hiding_calls(on_text))
        return _turn(reply, {str(tool["name"]) for tool in tools})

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

    def tutor(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]],
        on_text: Callable[[str], None] | None = None, learner: dict[str, object] | None = None,
    ) -> dict[str, object]:
        chat = [{"role": "system", "content": self.TUTOR + _learner(learner)}, *(_chat_message(message) for message in messages)]
        return _turn(self.model.step(chat, [{"type": "function", "function": tool} for tool in tools], _hiding_calls(on_text)), {str(tool["name"]) for tool in tools})

    def author(
        self, messages: list[dict[str, object]], tools: list[dict[str, object]], on_text: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        """备课的一步：工具在备课服务里执行，这里只加系统提示并调用模型。"""
        chat = [{"role": "system", "content": self.AUTHOR}, *(_chat_message(message) for message in messages)]
        return _turn(self.model.step(chat, [{"type": "function", "function": tool} for tool in tools], _hiding_calls(on_text)), {str(tool["name"]) for tool in tools})

    def draft_comment(self, playground_id: str, version_id: str, source: str, learner: dict[str, object] | None = None) -> str:
        """老师批改时的草稿：不带工具，一步写完。"""
        system = self.DRAFT
        course = self._skill(playground_id, version_id)
        if course is not None:
            system += "\n\n本课的讲解要点（JSON）：\n" + json.dumps(course, ensure_ascii=False, separators=(",", ":"))
        numbered = "\n".join(f"{index}| {line}" for index, line in enumerate(source.splitlines()[:400], 1))
        chat = [{"role": "system", "content": system + _learner(learner)}, {"role": "user", "content": f"学生提交的代码：\n{numbered}"}]
        text = _turn(self.model.step(chat, [], None))["content"]
        if not text.strip():
            raise CourseAiError("model returned an empty draft")
        return text.strip()

    def _skill(self, playground_id: str, version_id: str) -> dict[str, object] | None:
        try:
            skill = self.skills.read(playground_id, version_id)
        except CourseAiError:
            return None
        # 课程元数据（是否交作业）不是教学内容，不进提示词。
        return {key: value for key, value in skill.items() if key not in ("actions", "course", "requiresSubmission")}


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


def tutor_request(value: object) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    if not isinstance(value, dict) or set(value) != {"messages", "tools"}:
        raise ValueError("body must contain messages and tools")
    _, _, messages, tools = agent_request({"playgroundId": "tutor", "versionId": "tutor", **value})
    return messages, tools


def agent_request(value: object) -> tuple[str, str, list[dict[str, object]], list[dict[str, object]]]:
    if not isinstance(value, dict) or set(value) != {"playgroundId", "versionId", "messages", "tools"}:
        raise ValueError("body must contain playgroundId, versionId, messages and tools")
    playground_id, version_id = value["playgroundId"], value["versionId"]
    if not isinstance(playground_id, str) or re.fullmatch(r"[A-Za-z0-9._-]{1,100}", playground_id) is None:
        raise ValueError("playgroundId is invalid")
    if not isinstance(version_id, str) or not 1 <= len(version_id) <= 200:
        raise ValueError("versionId is invalid")
    messages, tools = value["messages"], value["tools"]
    if not isinstance(messages, list) or not 1 <= len(messages) <= MAX_MESSAGES:
        raise ValueError("messages are invalid")
    if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
        raise ValueError("tools are invalid")
    return playground_id, version_id, [_message(item) for item in messages], [_tool(item) for item in tools]


def _message(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("message must be an object")
    role = value.get("role")
    content = value.get("content")
    if not isinstance(content, str) or len(content) > MAX_CONTENT:
        raise ValueError("message content is invalid")
    if role == "user" and set(value) == {"role", "content"}:
        return value
    if role == "tool" and set(value) == {"role", "call", "content"} and _name(value["call"]):
        return value
    if role == "assistant" and set(value) - {"role", "content", "calls", "reasoning"} == set():
        calls = value.get("calls", [])
        reasoning = value.get("reasoning", "")
        if not isinstance(calls, list) or len(calls) > 16 or not isinstance(reasoning, str) or len(reasoning) > MAX_CONTENT:
            raise ValueError("assistant message is invalid")
        for call in calls:
            if (not isinstance(call, dict) or set(call) != {"id", "name", "arguments"}
                    or not _name(call["id"]) or not _name(call["name"])
                    or not isinstance(call["arguments"], str) or len(call["arguments"]) > MAX_CONTENT):
                raise ValueError("assistant tool call is invalid")
        return value
    raise ValueError("message role or fields are invalid")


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


def _chat_message(message: dict[str, object]) -> dict[str, object]:
    if message["role"] == "tool":
        return {"role": "tool", "tool_call_id": message["call"], "content": message["content"]}
    if message["role"] == "user":
        return {"role": "user", "content": message["content"]}
    chat: dict[str, object] = {"role": "assistant", "content": message["content"]}
    calls = message.get("calls") or []
    if calls:
        chat["tool_calls"] = [
            {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}}
            for call in calls
        ]
    if message.get("reasoning"):
        chat["reasoning_content"] = message["reasoning"]
    return chat


# 有的模型把工具调用写成正文 functions.名字({...})，而不是 tool_calls。
_WRITTEN_CALL = re.compile(r"functions\.([A-Za-z_]\w*)\s*\(\s*(\{.*?\})\s*\)", re.S)
_WRITTEN_CALL_START = re.compile(r"functions\.\w*(\s*\(.*)?$", re.S)


def _hiding_calls(on_text: Callable[[str], None] | None) -> Callable[[str], None] | None:
    """边生成边给学生看的文字，不带写成正文的调用。调用可能被拆在好几段里到达：在累积的全文上去掉调用，
    只发出新增的可见部分；结尾可能是一个调用的开头（连 "func" 这样的半截都算）时先压着，等后文到了再定。"""
    if on_text is None:
        return None
    buffer: list[str] = []
    shown = [""]

    def receive(text: str) -> None:
        buffer.append(text)
        visible = _WRITTEN_CALL_START.sub("", _WRITTEN_CALL.sub("", "".join(buffer)))
        visible = visible[: len(visible) - _call_prefix(visible)].rstrip()
        if visible.startswith(shown[0]) and len(visible) > len(shown[0]):
            on_text(visible[len(shown[0]):])
            shown[0] = visible

    return receive


def _call_prefix(text: str) -> int:
    """结尾有几个字符可能是 "functions." 的开头。"""
    marker = "functions."
    for size in range(min(len(marker), len(text)), 0, -1):
        if text.endswith(marker[:size]):
            return size
    return 0


def _recover_calls(content: str, names: set[str]) -> tuple[str, list[dict[str, object]]]:
    """名字是本轮的工具、参数是 JSON 对象的写成正文的调用，当作真的调用并从正文里删掉。"""
    calls: list[dict[str, object]] = []

    def take(match: re.Match[str]) -> str:
        name, arguments = match.group(1), match.group(2)
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return match.group(0)
        if name not in names or not isinstance(parsed, dict):
            return match.group(0)
        calls.append({"id": f"written-{uuid.uuid4().hex[:12]}", "name": name, "arguments": arguments})
        return ""

    stripped = _WRITTEN_CALL.sub(take, content)
    return (stripped.strip(), calls) if calls else (content, calls)


def _turn(reply: dict[str, object], names: set[str] | None = None) -> dict[str, object]:
    content = reply.get("content")
    calls = []
    for call in reply.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or not isinstance(call.get("id"), str):
            raise CourseAiError("model returned an invalid tool call")
        calls.append({
            "id": call["id"],
            "name": str(function.get("name", "")),
            "arguments": function.get("arguments") if isinstance(function.get("arguments"), str) else "{}",
        })
    text = content if isinstance(content, str) else ""
    if not calls and names:
        text, calls = _recover_calls(text, names)
    turn: dict[str, object] = {"content": text, "calls": calls}
    reasoning = reply.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        turn["reasoning"] = reasoning
    usage = reply.get("usage")
    if isinstance(usage, dict):
        parsed = {
            k: usage[k]
            for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            if is_int(usage.get(k))
        }
        if parsed:
            turn["usage"] = parsed
    if not turn["content"].strip() and not calls:
        raise CourseAiError("model returned neither text nor tool calls")
    return turn
