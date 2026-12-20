"""Knowledge-map concept index: historical ID rename migrations and alias matching."""

from __future__ import annotations

from collections.abc import Mapping

from picopg.server.platform.validation import is_int

EventKey = tuple[str, str, int]
COURSES_TRACKED = 50


class Concepts:
    """知识地图里的概念：换算旧 id，按别名把学生原话对应到概念。没有地图时原样使用证据里的 id。"""

    def __init__(self, knowledge: Mapping[str, object] | None) -> None:
        self.version = (
            knowledge.get("version", 0)
            if knowledge and is_int(knowledge.get("version"))
            else 0
        )
        items = [
            item
            for item in (knowledge or {}).get("concepts", [])
            if isinstance(item, Mapping)
        ]
        self.labels = {str(item["id"]): str(item.get("label", item["id"])) for item in items}
        self.requires = {
            str(item["id"]): [str(other) for other in item.get("requires", [])]
            for item in items
        }
        self.courses = {
            str(key): [str(item) for item in value]
            for key, value in (knowledge or {}).get("courses", {}).items()
        }
        # 课程包写的地图：只认按版本号编排的改名表，写坏的条目忽略，不让一门课拖垮所有学生的画像。
        migrations = (knowledge or {}).get("migrations", {})
        migrations = migrations if isinstance(migrations, Mapping) else {}
        self.renames = [
            migrations[key]
            for key in sorted((key for key in migrations if str(key).isdigit()), key=int)
            if isinstance(migrations[key], Mapping)
        ]
        # 一个字的别名（如 =、%）太容易误中，不用来匹配。
        self.words = [
            (word.lower(), str(item["id"]))
            for item in items
            for word in (str(item.get("label", "")), *item.get("aliases", []))
            if len(word) >= 2
        ]

    def id(self, raw: object) -> str | None:
        if not isinstance(raw, str) or not raw:
            return None
        if not self.labels:
            return raw
        for renames in self.renames:
            raw = renames.get(raw, raw)
        return raw if raw in self.labels else None

    def ids(self, raws: object) -> list[str]:
        found = [self.id(raw) for raw in raws] if isinstance(raws, list) else []
        return list(dict.fromkeys(item for item in found if item is not None))

    def mentioned(self, text: str) -> list[str]:
        lowered = text.lower()
        return list(dict.fromkeys(concept for word, concept in self.words if word in lowered))

    def label(self, concept: str) -> str:
        return self.labels.get(concept, concept)


def trim_courses(table: dict[str, tuple[EventKey, EventKey]]) -> None:
    if len(table) > COURSES_TRACKED:
        oldest = min(table, key=lambda course: table[course][1])
        del table[oldest]
