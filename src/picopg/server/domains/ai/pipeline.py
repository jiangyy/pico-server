"""Shared two-round JSON generation, extraction, and validation-feedback retry pipeline."""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from picopg.server.domains.ai.model import CourseAiError, Model, Thinking

_PLAYGROUND_SLUG = re.compile(r"[A-Za-z0-9._-]{1,100}")


def extract_json_object(content: str) -> dict[str, object] | None:
    """Extract the outermost JSON object from a model reply, or None if malformed."""
    try:
        parsed = json.loads(content[content.index("{") : content.rindex("}") + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def validate_course_ids(playground_id: object, version_id: object) -> tuple[str, str]:
    if not isinstance(playground_id, str) or _PLAYGROUND_SLUG.fullmatch(playground_id) is None:
        raise ValueError("playgroundId is invalid")
    if not isinstance(version_id, str) or not 1 <= len(version_id) <= 200:
        raise ValueError("versionId is invalid")
    return playground_id, version_id


def run_validated_json_rounds(
    model: Model,
    chat: list[dict[str, object]],
    *,
    thinking: Thinking,
    evaluate: Callable[[str, int], tuple[dict[str, object], list[str]]],
    error_label: str,
    retry_header: str = "有这些问题，请改好后重新输出整个 JSON：\n",
    allow_unresolved: bool = False,
) -> tuple[dict[str, object], list[str]]:
    """Run up to 2 model rounds, feeding back validation problems when round 0 fails."""
    conversation = list(chat)
    parsed: dict[str, object] = {}
    problems: list[str] = []
    for round_index in range(2):
        content = model.answer(conversation, thinking=thinking)
        parsed, problems = evaluate(content, round_index)
        if not problems:
            return parsed, []
        if round_index == 0:
            bullets = "\n".join(f"- {item}" for item in problems)
            conversation += [
                {"role": "assistant", "content": content},
                {"role": "user", "content": retry_header + bullets},
            ]
    if allow_unresolved:
        return parsed, problems
    raise CourseAiError(f"model returned an invalid {error_label}: " + "；".join(problems))
