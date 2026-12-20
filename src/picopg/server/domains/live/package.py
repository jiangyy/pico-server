"""A lesson as it is stored: the design, and the generated aids it uses.

Aids are data here. Their programs run only in the clients' sandbox; the server never evaluates them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from picopg.server.platform.validation import require_non_blank_text
from picopg.server.domains.live.runs import LessonError
from picopg.server.platform.persistence.packages import PackageError, validate_playground_id, version_id

_AID_TYPE = re.compile(r"aid\.[a-z0-9-]{1,64}")
_AID_KEYS = {"type", "title", "description", "model", "view"}
MAX_AIDS = 64


@dataclass(frozen=True, slots=True)
class LessonPackage:
    lesson_id: str
    title: str
    version_id: str
    payload: bytes
    #: 有没有只给老师自己看的讲稿。
    notes: bool


def read_package(value: Mapping[str, object]) -> LessonPackage:
    design = value.get("design")
    if not isinstance(design, Mapping) or not isinstance(design.get("slides"), list) or not design["slides"]:
        raise LessonError("design must have slides")
    if any(not isinstance(slide, Mapping) for slide in design["slides"]):
        raise LessonError("each slide must be an object")
    try:
        lesson_id = validate_playground_id(design.get("id"))
    except PackageError as error:
        raise LessonError("design id must be a lowercase slug") from error
    title = require_non_blank_text(design.get("title"), "design.title", error_type=LessonError)
    aids = value.get("aids", [])
    if not isinstance(aids, list) or len(aids) > MAX_AIDS:
        raise LessonError(f"aids must be an array of at most {MAX_AIDS}")
    for aid in aids:
        if not isinstance(aid, Mapping) or set(aid) != _AID_KEYS or not isinstance(aid["type"], str) or _AID_TYPE.fullmatch(aid["type"]) is None:
            raise LessonError("each aid must carry type, title, description, model and view")
    if len({aid["type"] for aid in aids}) != len(aids):
        raise LessonError("aids must not repeat a type")
    # 没有生成教具的课照旧只存设计本身：以前存下的每一版都还是同一个版本号。
    stored = {"design": design, "aids": aids} if aids else design
    payload = json.dumps(stored, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    return LessonPackage(lesson_id, title, version_id(payload), payload, any("notes" in slide for slide in design["slides"]))
