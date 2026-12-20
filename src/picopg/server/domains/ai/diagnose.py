"""助教的后台诊断：最小补丁、缺失概念与给老师的一句话。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from picopg.server.domains.ai.course import CourseSkills, OneSkill, read_optional_skill
from picopg.server.domains.ai.model import Model
from picopg.server.domains.ai.pipeline import (
    extract_json_object,
    run_validated_json_rounds,
    validate_course_ids,
)
from picopg.server.domains.ai.prompts_loader import load_prompt
from picopg.server.platform.validation import is_int

VERSION = "diagnose-v2"


class CourseDiagnose(Protocol):
    def diagnose(
        self, playground_id: str, version_id: str, request: dict[str, object]
    ) -> dict[str, object]: ...


class CourseDiagnoseService:
    def __init__(self, model: Model, skills: CourseSkills) -> None:
        self.prompt = load_prompt(VERSION, "diagnose prompt")
        self.model = model
        self.skills = skills

    def diagnose(
        self, playground_id: str, version_id: str, request: dict[str, object]
    ) -> dict[str, object]:
        skill = read_optional_skill(self.skills, playground_id, version_id)
        raw_concepts = skill.get("concepts", [])
        concepts = (
            [item for item in raw_concepts if isinstance(item, str)]
            if isinstance(raw_concepts, list)
            else []
        )
        chat: list[dict[str, object]] = [
            {
                "role": "system",
                "content": "\n\n".join(
                    part for part in (self.prompt, _course(skill, concepts)) if part
                ),
            },
            {
                "role": "user",
                "content": "\n\n".join(
                    part
                    for part in (_reference(request.get("reference")), _student(request))
                    if part
                ),
            },
        ]
        proposal, _ = run_validated_json_rounds(
            self.model,
            chat,
            thinking="high",
            evaluate=lambda content, _round: _proposal(content, concepts),
            error_label="diagnosis",
        )
        return {**proposal, "version": VERSION}


def _reference(reference: object) -> str:
    if isinstance(reference, str) and reference:
        return f"## 参考解（课程认为对的一种写法；学生可以有别的写法）\n```python\n{reference}\n```"
    return ""


def _course(skill: dict[str, object], concepts: list[str]) -> str:
    meanings = skill.get("meanings") if isinstance(skill.get("meanings"), dict) else {}
    parts = [
        f"## 课程规则\n{skill['rules']}" if isinstance(skill.get("rules"), str) else None,
        "## 课程的概念清单\n" + "、".join(concepts) if concepts else None,
        "## 课程给出的函数含义\n"
        + "\n".join(f"{name}：{meaning}" for name, meaning in meanings.items())
        if meanings
        else None,
    ]
    return "\n\n".join(part for part in parts if part)


def _student(request: dict[str, object]) -> str:
    deleted = request.get("deleted") or []
    rejected = request.get("rejected") or []
    parts = [
        str(request["evidence"]),
        "## 学生删掉过的代码（旧的在前）\n" + "\n".join(f"- `{line}`" for line in deleted)
        if deleted
        else None,
        "## 之前的诊断没通过验证（补丁应用后运行的结果）\n"
        + "\n".join(
            f"- 补丁 {json.dumps(item['proposal']['patch'], ensure_ascii=False)}：{item['result']}"  # type: ignore[index]
            for item in rejected  # type: ignore[attr-defined]
        )
        if rejected
        else None,
    ]
    return "\n\n".join(part for part in parts if part)


def _proposal(content: str, concepts: list[str]) -> tuple[dict[str, object], list[str]]:
    value = extract_json_object(content)
    if value is None:
        return {}, ["不是一个 JSON 对象"]
    patch = value.get("patch")
    problems = []
    edits = []
    if not isinstance(patch, list) or not patch:
        problems.append("patch 要是非空的数组")
    else:
        for item in patch:
            if (
                not isinstance(item, dict)
                or not is_int(item.get("line"))
                or not isinstance(item.get("old"), str)
                or not isinstance(item.get("text"), str)
            ):
                problems.append("patch 里每一处都要是 { line: 整数, old: 字符串, text: 字符串 }")
                break
            edits.append({"line": item["line"], "old": item["old"], "text": item["text"]})
    concept, note = value.get("concept"), value.get("note")
    if concepts and concept not in concepts:
        problems.append(f"concept 只能是 {'、'.join(concepts)} 里的一个")
    if not isinstance(note, str):
        problems.append("缺少 note")
    return {
        "patch": edits,
        "concept": concept if isinstance(concept, str) else "",
        "note": note if isinstance(note, str) else "",
    }, problems


def diagnose_request(value: object) -> tuple[str, str, dict[str, object]]:
    keys = {"playgroundId", "versionId", "evidence", "reference", "deleted", "rejected"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("body must contain " + ", ".join(sorted(keys)))
    playground_id, version_id = validate_course_ids(value["playgroundId"], value["versionId"])
    evidence, reference = value["evidence"], value["reference"]
    if not isinstance(evidence, str) or not 1 <= len(evidence) <= 30000:
        raise ValueError("evidence is invalid")
    if reference is not None and (not isinstance(reference, str) or len(reference) > 20000):
        raise ValueError("reference is invalid")
    deleted, rejected = value["deleted"], value["rejected"]
    if (
        not isinstance(deleted, list)
        or len(deleted) > 50
        or not all(isinstance(line, str) and len(line) <= 500 for line in deleted)
    ):
        raise ValueError("deleted is invalid")
    if (
        not isinstance(rejected, list)
        or len(rejected) > 5
        or not all(
            isinstance(item, dict)
            and isinstance(item.get("result"), str)
            and isinstance(item.get("proposal"), dict)
            and isinstance(item["proposal"].get("patch"), list)
            for item in rejected
        )
    ):
        raise ValueError("rejected is invalid")
    return (
        playground_id,
        version_id,
        {
            "evidence": evidence,
            "reference": reference,
            "deleted": deleted,
            "rejected": rejected,
        },
    )


def main() -> None:
    import sys

    from picopg.server.bootstrap.config import load_ai_model

    model = load_ai_model()
    if model is None:
        raise SystemExit("没有配置 PICOPG_AI_URL")
    skill = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    service = CourseDiagnoseService(model, OneSkill(skill))
    diagnosis = service.diagnose(str(skill.get("course")), "offline", json.load(sys.stdin))
    print(json.dumps({**diagnosis, "model": model.answered}, ensure_ascii=False))


if __name__ == "__main__":
    main()
