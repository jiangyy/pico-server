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
#: 阶段里的同一回事：名字只给老师看。
PUBLIC_BEAT_FIELDS = frozenset({"id", "changes"})
PRIVATE_BEAT_FIELDS = frozenset({"title"})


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
    if any(not _is_beats(slide.get("beats", [])) for slide in design["slides"]):
        raise LessonError("beats must be a list of objects")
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


def _is_beats(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(beat, Mapping) for beat in value)


def _only(value: Mapping[str, object], fields: frozenset[str]) -> dict[str, object]:
    return {key: item for key, item in value.items() if key in fields}


def _public_slide(slide: Mapping[str, object]) -> dict[str, object]:
    public = _only(slide, PUBLIC_SLIDE_FIELDS)
    if "beats" in public:
        public["beats"] = [_only(beat, PUBLIC_BEAT_FIELDS) for beat in slide["beats"]]
    return public


def public_design(design: Mapping[str, object]) -> dict[str, object]:
    """老师的一份里能给全班的部分；design 已经由 read_package 认过。"""
    return {**design, "slides": [_public_slide(slide) for slide in design["slides"]]}


def _refuse_extra(kind: str, extra: set[str], private_fields: frozenset[str]) -> None:
    if private := extra & private_fields:
        raise LessonError(f"design must not carry teacher-only {kind} fields: {sorted(private)}")
    if extra:
        raise LessonError(f"design has unknown {kind} fields: {sorted(extra)}")


def read_public_package(value: Mapping[str, object]) -> LessonPackage:
    """给全班的一份：页或阶段上带着别的字段就不收，不替送来的人悄悄去掉。"""
    package = read_package(value)
    slides = value["design"]["slides"]
    beats = [beat for slide in slides for beat in slide.get("beats", [])]
    _refuse_extra("slide", {key for slide in slides for key in slide} - PUBLIC_SLIDE_FIELDS, PRIVATE_SLIDE_FIELDS)
    _refuse_extra("beat", {key for beat in beats for key in beat} - PUBLIC_BEAT_FIELDS, PRIVATE_BEAT_FIELDS)
    return package
