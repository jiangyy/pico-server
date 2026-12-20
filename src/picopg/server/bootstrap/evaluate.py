"""离线评测用，和产品里同一份服务、同一份提示词，经 PICOPG_AI_URL 的 DSH 服务：

python -m picopg.server.bootstrap.evaluate <debrief|diagnose|follow|hint> <skill.json> < 请求 JSON
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from picopg.server.bootstrap.config import load_ai_model
from picopg.server.domains.ai import (
    CourseDebriefService,
    CourseDiagnoseService,
    CourseFollowService,
    CourseHintService,
    DshModel,
)
from picopg.server.domains.ai.course import OneSkill


def evaluate(
    name: str, model: DshModel, skill: dict[str, object], request: dict[str, object]
) -> dict[str, object]:
    """The service's reply, with the model that gave it."""
    skills, course, version = OneSkill(skill), str(skill.get("course")), "offline"
    if name == "debrief":
        reply = CourseDebriefService(model, skills).debrief(course, version, request)
    elif name == "diagnose":
        reply = CourseDiagnoseService(model, skills).diagnose(course, version, request)
    elif name == "follow":
        reply = CourseFollowService(model, skills).follow(course, version, request)
    elif name == "hint":
        reply = CourseHintService(model, skills).hint(
            course, version, request["evidence"], request.get("focus")
        )
    else:
        raise ValueError(f"there is no service {name!r}")
    return {**reply, "model": model.answered}


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        raise SystemExit("用法：evaluate <debrief|diagnose|follow|hint> <skill.json> < 请求 JSON")
    model = load_ai_model()
    if model is None:
        raise SystemExit("没有配置 PICOPG_AI_URL")
    skill = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    print(json.dumps(evaluate(argv[0], model, skill, json.load(sys.stdin)), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
