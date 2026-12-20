"""助教的“跟”：每次尝试之后模型写一份思路笔记，学生看不到。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Protocol

from picopg.server.domains.ai.course import CourseSkills, OneSkill, read_optional_skill
from picopg.server.domains.ai.model import Model
from picopg.server.domains.ai.pipeline import (
    extract_json_object,
    run_validated_json_rounds,
    validate_course_ids,
)
from picopg.server.domains.ai.process import process_section
from picopg.server.domains.ai.prompts_loader import load_prompt
from picopg.server.platform.validation import is_int

VERSION = os.environ.get("PICOPG_FOLLOW_PROMPT", "follow-v5")
GAPS = ("plan", "expression", "execution")
ACTIONS = ("edit", "run", "debug", "stop")


class CourseFollow(Protocol):
    def follow(
        self,
        playground_id: str,
        version_id: str,
        request: dict[str, object],
        learner: dict[str, object] | None = None,
    ) -> dict[str, object]: ...


class CourseFollowService:
    def __init__(self, model: Model, skills: CourseSkills) -> None:
        self.prompt = load_prompt(VERSION, "PICOPG_FOLLOW_PROMPT")
        self.model = model
        self.skills = skills

    def follow(
        self,
        playground_id: str,
        version_id: str,
        request: dict[str, object],
        learner: dict[str, object] | None = None,
    ) -> dict[str, object]:
        skill = read_optional_skill(self.skills, playground_id, version_id)
        thread = [
            {"role": turn["role"], "content": turn["content"]}
            for turn in request["thread"]  # type: ignore[union-attr]
        ]
        reference = _reference(request.get("reference"))
        if reference:
            thread[0] = {**thread[0], "content": f"{reference}\n\n{thread[0]['content']}"}
        system_parts = (
            self.prompt,
            _course(skill),
            process_section(
                learner,
                "他在这些点上栽过：卡住时用一句话提醒；上次没做完的题可以点一句。",
            ),
        )
        chat: list[dict[str, object]] = [
            {"role": "system", "content": "\n\n".join(part for part in system_parts if part)},
            *thread,
        ]
        note, _ = run_validated_json_rounds(
            self.model,
            chat,
            thinking="off",
            evaluate=lambda content, _round: _note(content),
            error_label="note",
            retry_header="这份笔记有这些问题，请改好后重新输出整个 JSON：\n",
        )
        return {**note, "version": VERSION}


def _reference(reference: object) -> str:
    if isinstance(reference, str) and reference:
        return (
            "## 参考解（课程认为对的一种写法；学生可以有自己的写法，按他的走）\n"
            f"```python\n{reference}\n```"
        )
    return ""


def _course(skill: dict[str, object]) -> str:
    meanings = skill.get("meanings") if isinstance(skill.get("meanings"), dict) else {}
    raw_concepts = skill.get("concepts", [])
    concepts = (
        [item for item in raw_concepts if isinstance(item, str)]
        if isinstance(raw_concepts, list)
        else []
    )
    parts = [
        f"## 题目\n{skill['teaches']}" if isinstance(skill.get("teaches"), str) else None,
        f"## 课程规则\n{skill['rules']}" if isinstance(skill.get("rules"), str) else None,
        "## 课程的概念清单\n" + "、".join(concepts) if concepts else None,
        "## 课程给出的函数含义\n"
        + "\n".join(f"{name}：{meaning}" for name, meaning in meanings.items())
        if meanings
        else None,
    ]
    return "\n\n".join(part for part in parts if part)


def _is_int_list(items: object) -> bool:
    return isinstance(items, list) and all(is_int(item) for item in items)


def _note(content: str) -> tuple[dict[str, object], list[str]]:
    value = extract_json_object(content)
    if value is None:
        return {}, ["不是一个 JSON 对象"]
    problems = []
    belief, nxt, want, basis = (
        value.get("belief"),
        value.get("next"),
        value.get("want"),
        value.get("basis"),
    )
    if not isinstance(value.get("doing"), str):
        problems.append("缺少 doing")
    if (
        not isinstance(belief, dict)
        or not isinstance(belief.get("text"), str)
        or not _is_int_list(belief.get("lines"))
        or not _is_int_list(belief.get("steps"))
    ):
        problems.append("belief 要是 { text, lines: [整数], steps: [整数] }")
    if value.get("question") is not None and not isinstance(value.get("question"), str):
        problems.append("question 要是字符串或 null")
    if value.get("gap") not in GAPS:
        problems.append(f"gap 只能是 {'、'.join(GAPS)}")
    if (
        not isinstance(nxt, dict)
        or nxt.get("action") not in ACTIONS
        or not _is_int_list(nxt.get("lines"))
    ):
        problems.append(f"next 要是 {{ action: {'|'.join(ACTIONS)}, lines: [整数] }}")
    if (
        not isinstance(want, dict)
        or want.get("say") not in ("wait", "speak")
        or not isinstance(want.get("why"), str)
    ):
        problems.append("want 要是 { say: wait|speak, why }")
    if not isinstance(basis, list) or not all(
        isinstance(item, dict)
        and is_int(item.get("attempt"))
        and (item.get("line") is None or is_int(item.get("line")))
        for item in basis
    ):
        problems.append("basis 要是 [{ attempt: 整数, line: 整数或 null }]")
    lacks = value.get("lacks", [])
    if (
        not isinstance(lacks, list)
        or len(lacks) > 3
        or not all(
            isinstance(item, dict)
            and isinstance(item.get("what"), str)
            and isinstance(item.get("seen"), list)
            and all(isinstance(piece, str) for piece in item["seen"])
            for item in lacks
        )
    ):
        problems.append("lacks 要是最多 3 条 [{ what, seen: [代码片段] }]")
    if problems:
        return {}, problems
    assert isinstance(belief, dict) and isinstance(nxt, dict) and isinstance(want, dict)
    assert isinstance(basis, list)
    return {
        "lacks": [{"what": item["what"], "seen": item["seen"]} for item in lacks],
        "doing": value["doing"],
        "question": value.get("question"),
        "gap": value["gap"],
        "belief": {"text": belief["text"], "lines": belief["lines"], "steps": belief["steps"]},
        "next": {"action": nxt["action"], "lines": nxt["lines"]},
        "want": {"say": want["say"], "why": want["why"]},
        "basis": [{"attempt": item["attempt"], "line": item.get("line")} for item in basis],
    }, []


def follow_request(value: object) -> tuple[str, str, dict[str, object]]:
    keys = {"playgroundId", "versionId", "reference", "thread"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("body must contain " + ", ".join(sorted(keys)))
    playground_id, version_id = validate_course_ids(value["playgroundId"], value["versionId"])
    reference, thread = value["reference"], value["thread"]
    if reference is not None and (not isinstance(reference, str) or len(reference) > 20000):
        raise ValueError("reference is invalid")
    if (
        not isinstance(thread, list)
        or not 1 <= len(thread) <= 100
        or not all(
            isinstance(turn, dict)
            and set(turn) == {"role", "content"}
            and turn["role"] == ("user" if index % 2 == 0 else "assistant")
            and isinstance(turn["content"], str)
            and 1 <= len(turn["content"]) <= 20000
            for index, turn in enumerate(thread)
        )
        or len(thread) % 2 == 0
    ):
        raise ValueError(
            "thread must alternate user and assistant turns, starting and ending with user"
        )
    return playground_id, version_id, {"reference": reference, "thread": thread}


def main() -> None:
    import sys

    from picopg.server.bootstrap.config import load_ai_model

    model = load_ai_model()
    if model is None:
        raise SystemExit("没有配置 PICOPG_AI_URL")
    skill = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    note = CourseFollowService(model, OneSkill(skill)).follow(
        str(skill.get("course")), "offline", json.load(sys.stdin)
    )
    print(json.dumps({**note, "model": model.answered}, ensure_ascii=False))


if __name__ == "__main__":
    main()
