"""按课程 id 给出 skill；没有的课和没配置一样。"""

from __future__ import annotations

from picopg.server.domains.ai.model import CourseAiError


class SkillTable:
    def __init__(self, skills: dict[str, dict[str, object]]) -> None:
        self.skills = skills

    def read(self, playground_id: str, version_id: str | None = None) -> dict[str, object]:
        if playground_id not in self.skills:
            raise CourseAiError(f"course AI is not configured for {playground_id!r}")
        return self.skills[playground_id]
