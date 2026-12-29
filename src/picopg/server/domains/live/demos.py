"""What the teacher showed on each page and beat, kept so that a class can open the lesson again after it ended.

A frame is one page on one beat: ``{"slide": id, "beat": id or None, "parts": {...}}``, with the parts named as in
the class's picture. A snapshot lists its frames by content, so saving one frame again never copies the others.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path

from picopg.server.domains.live.package import PRIVATE_SLIDE_FIELDS
from picopg.server.domains.live.runs import LessonError
from picopg.server.platform.persistence.packages import FilePackageStore, version_id

_PAGE_PARTS = ("beat", "shown", "links", "ink")


def _ids(items: object) -> frozenset[str]:
    return frozenset(
        item["id"]
        for item in (items if isinstance(items, list) else ())
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    )


class Outline:
    """一份公开课包里有哪些页、阶段和教具：示范和开放范围只能说这些。"""

    def __init__(self, package: Mapping[str, object]) -> None:
        design = package.get("design", package)
        self._slides = {
            slide["id"]: (_ids(slide.get("beats")), _ids(slide.get("objects")))
            for slide in design["slides"]
            if isinstance(slide.get("id"), str)
        }

    def scopes(self, value: object) -> tuple[str, ...]:
        known = {f"{slide}/{name}" for slide, (_, objects) in self._slides.items() for name in objects}
        if (
            not isinstance(value, list)
            or not all(isinstance(scope, str) and scope in known for scope in value)
            or len(set(value)) != len(value)
        ):
            raise LessonError("scopes must list objects of this lesson, each once")
        return tuple(value)

    def frames(self, value: object) -> list[dict]:
        if not isinstance(value, list):
            raise LessonError("frames must be an array")
        for frame in value:
            self._check(frame)
        if len({(frame["slide"], frame["beat"]) for frame in value}) != len(value):
            raise LessonError("frames must not repeat a beat")
        return value

    def _check(self, frame: object) -> None:
        if (
            not isinstance(frame, dict)
            or set(frame) != {"slide", "beat", "parts"}
            or not isinstance(frame["slide"], str)
            or not isinstance(frame["beat"], str | None)
            or not isinstance(frame["parts"], dict)
        ):
            raise LessonError("a frame has a slide, a beat and parts")
        slide, beat, parts = frame["slide"], frame["beat"], frame["parts"]
        if slide not in self._slides:
            raise LessonError("a frame shows a page of this lesson")
        beats, objects = self._slides[slide]
        if beat is not None and beat not in beats or parts.get(f"{slide}/beat", beat) != beat:
            raise LessonError("a frame shows one beat of its page")
        for key in parts:
            page, _, part = key.partition("/")
            name, _, piece = part.partition("/")
            if page != slide or not (
                part in _PAGE_PARTS or name in objects and piece and piece not in PRIVATE_SLIDE_FIELDS
            ):
                raise LessonError("a frame carries only the public parts of its page")


class Demonstrations:
    def __init__(self, root: Path) -> None:
        self._store = FilePackageStore(root)

    def _put(self, run_id: str, value: object) -> str:
        payload = json.dumps(
            value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode()
        digest = version_id(payload)
        self._store.put(run_id, digest, payload)
        return digest

    def _listed(self, run_id: str, snapshot: str | None) -> list[dict]:
        return [] if snapshot is None else json.loads(self._store.read(run_id, snapshot))

    def merge(self, run_id: str, snapshot: str | None, frames: Iterable[dict]) -> str:
        """换上送来的几帧，别的照旧；parts 为空的一帧是去掉它，那一阶段回到备课稿。"""
        listed = {(item["slide"], item["beat"]): item for item in self._listed(run_id, snapshot)}
        for frame in frames:
            place = frame["slide"], frame["beat"]
            if frame["parts"]:
                listed[place] = {
                    "slide": place[0], "beat": place[1], "frame": self._put(run_id, frame)
                }
            else:
                listed.pop(place, None)
        return self._put(run_id, list(listed.values()))

    def read(self, run_id: str, snapshot: str | None) -> list[dict]:
        return [
            json.loads(self._store.read(run_id, item["frame"]))
            for item in self._listed(run_id, snapshot)
        ]
