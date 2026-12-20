"""做对之后的复盘：思路判断、更干净写法、数学抽象与分步讲解。"""

from __future__ import annotations

import json
import os
import re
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

VERSION = os.environ.get("PICOPG_DEBRIEF_PROMPT", "debrief-v4")
TEXTS = ("idea", "right", "cleaner", "cleaner_why", "math", "better", "complexity", "edges")


class CourseDebrief(Protocol):
    def debrief(
        self,
        playground_id: str,
        version_id: str,
        request: dict[str, object],
        learner: dict[str, object] | None = None,
    ) -> dict[str, object]: ...


class CourseDebriefService:
    def __init__(self, model: Model, skills: CourseSkills) -> None:
        self.prompt = load_prompt(VERSION, "PICOPG_DEBRIEF_PROMPT")
        self.model = model
        self.skills = skills

    def debrief(
        self,
        playground_id: str,
        version_id: str,
        request: dict[str, object],
        learner: dict[str, object] | None = None,
    ) -> dict[str, object]:
        skill = read_optional_skill(self.skills, playground_id, version_id)
        parts = [
            f"## 课程规则\n{skill['rules']}" if isinstance(skill.get("rules"), str) else None,
            f"## 他做对的代码\n```python\n{request['source']}\n```",
            f"## 代码跑出来的事实\n{request['facts']}",
            f"## 课程的参考解\n```python\n{request['reference']}\n```"
            if isinstance(request.get("reference"), str)
            else None,
        ]
        system_content = self.prompt + process_section(
            learner,
            "以前教过、这次又犯的点，换一种说法，或者直接点出「又是这个」；没犯过的照常讲。",
        )
        chat: list[dict[str, object]] = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": "\n\n".join(part for part in parts if part)},
        ]
        rejected = request.get("rejected")
        if isinstance(rejected, dict):
            chat += [
                {
                    "role": "assistant",
                    "content": json.dumps(rejected["debrief"], ensure_ascii=False),
                },
                {
                    "role": "user",
                    "content": f"代码跑过了，有这些问题，请改好后重新输出整个 JSON：\n{rejected['result']}",
                },
            ]

        def evaluate(content: str, round_index: int) -> tuple[dict[str, object], list[str]]:
            debrief, hard_problems = _debrief(content)
            if hard_problems:
                return debrief, hard_problems
            if round_index == 0:
                return debrief, _pace(debrief["lectures"], str(request["source"]))  # type: ignore[arg-type]
            return debrief, []

        debrief, _ = run_validated_json_rounds(
            self.model,
            chat,
            thinking="high",
            evaluate=evaluate,
            error_label="debrief",
        )
        return {**debrief, "version": VERSION}


def _debrief(content: str) -> tuple[dict[str, object], list[str]]:
    value = extract_json_object(content)
    if value is None:
        return {}, ["输出不是一个 JSON 对象"]
    problems = [
        f"缺少 {key}"
        for key in TEXTS
        if not isinstance(value.get(key), str) or (key != "edges" and not value[key].strip())
    ]
    better = value.get("better_code")
    if better is not None and not isinstance(better, str):
        problems.append("better_code 要么是代码，要么是 null")
    debrief: dict[str, object] = {
        key: _code(value[key]) if key == "cleaner" else value[key].strip()
        for key in TEXTS
        if isinstance(value.get(key), str)
    }
    debrief["better_code"] = (
        _code(better) if isinstance(better, str) and better.strip() else None
    )
    lectures, wrong = _lectures(value.get("lectures"))
    debrief["lectures"] = lectures
    return debrief, problems + wrong


def _lectures(value: object) -> tuple[list[dict[str, object]], list[str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 2:
        return [], ["lectures 要有 1–2 份讲解"]
    lectures: list[dict[str, object]] = []
    problems: list[str] = []
    for number, lecture in enumerate(value, 1):
        steps = lecture.get("steps") if isinstance(lecture, dict) else None
        if (
            not isinstance(lecture, dict)
            or not isinstance(lecture.get("title"), str)
            or not isinstance(steps, list)
            or not steps
        ):
            problems.append(f"第 {number} 份讲解要有 title 和 steps")
            continue
        shaped = []
        for step in steps:
            beats = step.get("beats") if isinstance(step, dict) else None
            if (
                not isinstance(beats, list)
                or not beats
                or not all(
                    isinstance(beat, dict) and isinstance(beat.get("say"), str) for beat in beats
                )
            ):
                problems.append(f"第 {number} 份讲解的每一步要有 beats，每句有 say")
                break
            shaped.append({
                "title": step.get("title") if isinstance(step.get("title"), str) else None,
                "beats": [
                    {
                        "say": beat["say"],
                        **(
                            {"write": _code(beat["write"])}
                            if isinstance(beat.get("write"), str) and beat["write"].strip()
                            else {}
                        ),
                    }
                    for beat in beats
                ],
            })
        else:
            if not any("write" in beat for step in shaped for beat in step["beats"]):
                problems.append(f"第 {number} 份讲解要写出代码（write）")
            lectures.append({"title": lecture["title"], "steps": shaped})
    return lectures, problems


def _pace(lectures: list[dict[str, object]], source: str) -> list[str]:
    advice: list[str] = []
    for number, lecture in enumerate(lectures, 1):
        code = source
        for step in lecture["steps"]:  # type: ignore[union-attr]
            beats = step["beats"]
            writes = [beat for beat in beats if "write" in beat]
            if writes and len(beats) < 2:
                advice.append(
                    f"第 {number} 份讲解的「{step['title'] or '某一步'}」只有一句就写了代码：拆成几句，先讲为什么，再一句写一两行"
                )
            for beat in writes:
                before = set(code.split("\n"))
                added = [
                    line
                    for line in beat["write"].split("\n")
                    if line.strip() and line not in before
                ]
                if len(added) > 5:
                    advice.append(
                        f"第 {number} 份讲解「{beat['say'][:20]}……」一句写出了 {len(added)} 行新代码，拆成几句、每句一两行"
                    )
                code = beat["write"]
    return advice


def _code(text: str) -> str:
    fenced = re.search(r"```(?:python)?\n(.*?)```", text, re.S)
    return (fenced.group(1) if fenced else text).strip("\n") + "\n"


def debrief_request(value: object) -> tuple[str, str, dict[str, object]]:
    required = {"playgroundId", "versionId", "source", "facts"}
    allowed = required | {"reference", "rejected"}
    if not isinstance(value, dict) or not required <= set(value) <= allowed:
        raise ValueError("body must contain playgroundId, versionId, source and facts")
    playground_id, version_id = validate_course_ids(value["playgroundId"], value["versionId"])
    for key, limit in (("source", 20000), ("facts", 20000)):
        if not isinstance(value[key], str) or not 1 <= len(value[key]) <= limit:
            raise ValueError(f"{key} is invalid")
    if value.get("reference") is not None and (
        not isinstance(value["reference"], str) or len(value["reference"]) > 20000
    ):
        raise ValueError("reference is invalid")
    rejected = value.get("rejected")
    if rejected is not None and (
        not isinstance(rejected, dict)
        or set(rejected) != {"debrief", "result"}
        or not isinstance(rejected["result"], str)
    ):
        raise ValueError("rejected is invalid")
    return (
        playground_id,
        version_id,
        {key: value.get(key) for key in ("source", "facts", "reference", "rejected")},
    )


def main() -> None:
    import sys

    from picopg.server.bootstrap.config import load_ai_model

    model = load_ai_model()
    if model is None:
        raise SystemExit("没有配置 PICOPG_AI_URL")
    skill = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    service = CourseDebriefService(model, OneSkill(skill))
    debrief = service.debrief(str(skill.get("course")), "offline", json.load(sys.stdin))
    print(json.dumps({**debrief, "model": model.answered}, ensure_ascii=False))


if __name__ == "__main__":
    main()
