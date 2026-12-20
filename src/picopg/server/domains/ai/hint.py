"""助教的第 ① 级提示：加载外部版本化提示词，走统一两轮校验重试管道。"""

from __future__ import annotations

import json
import re
from typing import Protocol

from picopg.server.domains.ai.course import CourseSkills, OneSkill, read_optional_skill
from picopg.server.domains.ai.model import CourseAiError, Model
from picopg.server.domains.ai.pipeline import (
    extract_json_object,
    run_validated_json_rounds,
    validate_course_ids,
)
from picopg.server.domains.ai.process import process_section
from picopg.server.domains.ai.prompts_loader import load_prompt
from picopg.server.platform.validation import is_int

VERSION = "hint-v1"
FILLER = re.compile("看看|想一想|想想|读读|试试|注意")


class CourseHint(Protocol):
    def hint(
        self,
        playground_id: str,
        version_id: str,
        evidence: str,
        focus: str | None,
        learner: dict[str, object] | None = None,
    ) -> dict[str, object]: ...


class CourseHintService:
    def __init__(self, model: Model, skills: CourseSkills) -> None:
        self.prompt = load_prompt(VERSION, "hint prompt")
        self.model = model
        self.skills = skills

    def hint(
        self,
        playground_id: str,
        version_id: str,
        evidence: str,
        focus: str | None,
        learner: dict[str, object] | None = None,
    ) -> dict[str, object]:
        skill = read_optional_skill(self.skills, playground_id, version_id)
        rules = skill.get("rules")
        meanings = skill.get("meanings") if isinstance(skill.get("meanings"), dict) else {}
        signature = next(
            (name for name in meanings if focus is not None and str(name).startswith(f"{focus}(")),
            None,
        )
        concept = None if signature is None else f"{signature} 就是一句话：{meanings[signature]}。"
        parts = [
            f"## 课程规则\n{rules}" if isinstance(rules, str) else None,
            "## 课程给出的函数含义\n"
            + "\n".join(f"{name}：{meaning}" for name, meaning in meanings.items())
            if meanings
            else None,
            evidence,
            None
            if concept is None
            else f"## 第一句（课程给出，已经定了，不用你写）\n{concept}\n你只写 reason，它接在这一句后面。",
        ]
        first = "" if concept is None else "里的第二句 reason（第一句由课程给出，见证据里的“第一句”）"
        system_content = self.prompt.format(first=first) + process_section(
            learner,
            "教过的点这次一句话提醒就够，可以拿那门课打比方；只是碰到过的点当第一次遇到，讲清楚。",
        )
        chat: list[dict[str, object]] = [
            {"role": "system", "content": system_content},
            {"role": "user", "content": "\n\n".join(part for part in parts if part)},
        ]

        def evaluate(content: str, _round: int) -> tuple[dict[str, object], list[str]]:
            parsed = _written(content)
            if concept is not None:
                parsed["concept"] = concept
            return parsed, _problems(parsed, concept is None)

        hint, problems = run_validated_json_rounds(
            self.model,
            chat,
            thinking="high",
            evaluate=evaluate,
            error_label="hint",
            allow_unresolved=True,
        )
        return {**hint, "problems": problems}


def _written(content: str) -> dict[str, object]:
    value = extract_json_object(content)
    if value is None:
        raise CourseAiError(f"model returned an invalid hint: {content[:200]!r}")
    glosses = value.get("glosses")
    fixes = value.get("fixes")
    return {
        "fixes": [
            {
                "why": item["why"],
                **({"review": item["review"]} if isinstance(item.get("review"), str) else {}),
                "edits": [
                    {"line": edit["line"], "old": edit["old"], "new": edit["new"]}
                    for edit in item.get("edits", [])
                    if isinstance(edit, dict)
                    and is_int(edit.get("line"))
                    and isinstance(edit.get("old"), str)
                    and isinstance(edit.get("new"), str)
                ],
            }
            for item in fixes
            if isinstance(item, dict)
            and isinstance(item.get("why"), str)
            and isinstance(item.get("edits"), list)
        ][:3]
        if isinstance(fixes, list)
        else [],
        **{
            key: value[key]
            for key in ("diagnosis", "concept", "reason", "header")
            if isinstance(value.get(key), str)
        },
        "example": value["example"].strip("\n")
        if isinstance(value.get("example"), str) and value["example"].strip()
        else None,
        "glosses": [
            {"line": item["line"], "text": item["text"]}
            for item in glosses
            if isinstance(item, dict)
            and is_int(item.get("line"))
            and isinstance(item.get("text"), str)
        ]
        if isinstance(glosses, list)
        else [],
    }


def _problems(hint: dict[str, object], check_concept: bool) -> list[str]:
    problems = []
    concept, reason = str(hint.get("concept", "")), str(hint.get("reason", ""))
    if not reason:
        problems.append("缺少 reason")
    if check_concept and len(concept) > 30:
        problems.append(f"concept {len(concept)} 字，超过 30")
    if len(reason) > 60:
        problems.append(f"reason {len(reason)} 字，超过 60")
    if "\n" in concept.strip() or "\n" in reason.strip():
        problems.append("concept、reason 只写一行，多行代码放进 example")
    example = hint.get("example")
    if isinstance(example, str) and len(example.split("\n")) > 8:
        problems.append(f"example {len(example.split(chr(10)))} 行，超过 8 行")
    glosses = hint.get("glosses", [])
    assert isinstance(glosses, list)
    if len(glosses) > 5:
        problems.append(f"行旁说明 {len(glosses)} 条，超过 5 条")
    for gloss in glosses:
        if len(gloss["text"]) > 25:
            problems.append(f"第 {gloss['line']} 行说明 {len(gloss['text'])} 字，超过 25")
    for field_name, text in (("concept", concept), ("reason", reason)):
        if FILLER.search(text):
            problems.append(f"{field_name} 里有叫学生去做什么的话")
    return problems


def hint_request(value: object) -> tuple[str, str, str, str | None]:
    if not isinstance(value, dict) or set(value) != {
        "playgroundId",
        "versionId",
        "evidence",
        "focus",
    }:
        raise ValueError("body must contain playgroundId, versionId, evidence and focus")
    playground_id, version_id = validate_course_ids(value["playgroundId"], value["versionId"])
    evidence, focus = value["evidence"], value["focus"]
    if not isinstance(evidence, str) or not 1 <= len(evidence) <= 30000:
        raise ValueError("evidence is invalid")
    if focus is not None and (
        not isinstance(focus, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", focus) is None
    ):
        raise ValueError("focus is invalid")
    return playground_id, version_id, evidence, focus


def main() -> None:
    import sys
    from pathlib import Path

    from picopg.server.bootstrap.config import load_ai_model

    model = load_ai_model()
    if model is None:
        raise SystemExit("没有配置 PICOPG_AI_URL")
    skill = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    service = CourseHintService(model, OneSkill(skill))
    request = json.load(sys.stdin)
    hint = service.hint(
        str(skill.get("course")), "offline", request["evidence"], request.get("focus")
    )
    print(json.dumps({**hint, "model": model.answered}, ensure_ascii=False))


if __name__ == "__main__":
    main()
