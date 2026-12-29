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
#: 全班都读得到的页字段；没列在这里的都当作只给老师的。讲台的页多了公开字段，要先加到这里。
PUBLIC_SLIDE_FIELDS = frozenset(
    {"id", "title", "defaultPanels", "capsuleActions", "bindings", "objects", "beats"}
)
#: 讲台里只给老师自己看的页字段：讲稿和引导代码。
PRIVATE_SLIDE_FIELDS = frozenset({"notes", "writing"})


@dataclass(frozen=True, slots=True)
class LessonPackage:
    lesson_id: str
    title: str
    version_id: str
    payload: bytes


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
    return LessonPackage(lesson_id, title, version_id(payload), payload)


def public_design(design: Mapping[str, object]) -> dict[str, object]:
    """老师的一份里能给全班的部分；design 已经由 read_package 认过。"""
    slides = [
        {key: value for key, value in slide.items() if key in PUBLIC_SLIDE_FIELDS}
        for slide in design["slides"]
    ]
    return {**design, "slides": slides}


def read_public_package(value: Mapping[str, object]) -> LessonPackage:
    """给全班的一份：页上带着别的字段就不收，不替送来的人悄悄去掉。"""
    package = read_package(value)
    extra = {key for slide in value["design"]["slides"] for key in slide} - PUBLIC_SLIDE_FIELDS
    if private := extra & PRIVATE_SLIDE_FIELDS:
        raise LessonError(f"design must not carry teacher-only slide fields: {sorted(private)}")
    if extra:
        raise LessonError(f"design has unknown slide fields: {sorted(extra)}")
    return package
