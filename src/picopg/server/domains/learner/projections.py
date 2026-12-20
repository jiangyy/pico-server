"""Course-scoped and coach-scoped projections derived from a learner's reduced profile."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from picopg.server.domains.learner.concepts import Concepts
from picopg.server.domains.learner.reducer import due

# 助教的提示词读的那一片过程画像：只给结论，不给整份画像。
COACH_LIMIT = 600
COACH_STATES = {"met": "碰到过", "taught": "教过", "independent": "独立用对过"}
COACH_OUTCOMES = {
    "self": "自己改对",
    "hint": "照提示改对",
    "ghost": "接受 ghost",
    "answer": "要了答案",
    "left": "没解开",
}
COACH_METHOD_TEXT = {
    "locate": "指出位置",
    "explain": "讲清原理",
    "recall": "指回写过的代码",
    "demo": "演示",
    "answer": "给出改法",
}
# 过程状态排在前面的先说：自己用过的比教过的更要紧。
_COACH_RANK = {"independent": 0, "taught": 1, "met": 2}


def for_course(
    profile: Mapping[str, object],
    course: str,
    knowledge: Mapping[str, object] | None,
    now: datetime,
) -> dict[str, object]:
    """课程里的 AI 只需要本课的概念、本课概念不牢的先修、本课的误区与学习习惯。"""
    concepts = Concepts(knowledge)
    own = set(concepts.courses.get(course, []))
    rows = {
        str(row["concept"]): row
        for row in profile.get("concepts", [])
        if isinstance(row, Mapping)
    }
    weak_requires = {
        required
        for concept in own
        for required in concepts.requires.get(concept, [])
        if required not in own and rows.get(required, {}).get("status") == "shaky"
    }
    return {
        "concepts": [
            _course_row(concept, row, own)
            for concept, row in rows.items()
            if concept in own or concept in weak_requires
        ],
        "misconceptions": [
            entry
            for entry in profile.get("misconceptions", [])
            if isinstance(entry, Mapping)
            and (entry.get("course") == course or own & set(entry.get("concepts", [])))
        ],
        "habits": profile.get("habits", {}),
        "due": [
            concept
            for concept in due(profile, now)
            if concept in own or concept in weak_requires
        ],
        "open": [
            entry
            for entry in profile.get("open", [])
            if isinstance(entry, Mapping) and entry.get("course") == course
        ],
        "unfinished": [
            entry
            for entry in profile.get("unfinished", [])
            if isinstance(entry, Mapping) and entry.get("course") == course
        ],
    }


def _course_row(concept: str, row: Mapping[str, object], own: set[str]) -> dict[str, object]:
    """本课的概念带上过程状态与教学记录；先修概念只留原有的判断。"""
    if concept in own:
        return {name: value for name, value in row.items() if name != "lacks"}
    return {
        name: value
        for name, value in row.items()
        if name not in ("state", "taught", "anchor", "lacks")
    }


def for_coach(
    profile: Mapping[str, object],
    course: str,
    knowledge: Mapping[str, object] | None,
    limit: int = COACH_LIMIT,
) -> str | None:
    """助教读的那一片：本课的概念他以前怎么教的、有没有后来自己用对，还有上次没做完的题。

    只给结论性的几行：别的课的概念不给，原始证据也不给。
    """
    concepts = Concepts(knowledge)
    own = set(concepts.courses.get(course, []))
    rows = {
        str(row["concept"]): row
        for row in profile.get("concepts", [])
        if isinstance(row, Mapping)
    }
    states = []
    for concept in own:
        row = rows.get(concept)
        if row is None or not isinstance(row.get("state"), str):
            continue
        states.append(
            (_COACH_RANK.get(str(row["state"]), 3), concepts.label(concept), _coach_state(row))
        )
    lines = [f"· {label}：{text}" for _, label, text in sorted(states)]
    for entry in profile.get("unfinished", []):
        if isinstance(entry, Mapping) and entry.get("course") == course:
            lines.append(f"· 这门课上次没做完：{_coach_unfinished(entry, concepts)}")
    return _coach_text(lines, limit)


def _coach_state(row: Mapping[str, object]) -> str:
    state = str(row["state"])
    text = COACH_STATES.get(state, state)
    if state == "taught":
        taught = row.get("taught")
        last = (
            taught[-1]
            if isinstance(taught, list) and taught and isinstance(taught[-1], Mapping)
            else {}
        )
        parts = [
            str(last.get("course", "")),
            COACH_METHOD_TEXT.get(str(last.get("method", "")), ""),
            COACH_OUTCOMES.get(str(last.get("outcome", "")), ""),
        ]
        detail = " · ".join(part for part in parts if part)
        return f"{text}（{detail}）" if detail else text
    anchor = row.get("anchor")
    if (
        state == "independent"
        and isinstance(anchor, Mapping)
        and isinstance(anchor.get("course"), str)
        and anchor["course"]
    ):
        return f"{text}（先在「{anchor['course']}」学的）"
    return text


def _coach_unfinished(entry: Mapping[str, object], concepts: Concepts) -> str:
    idea = entry.get("idea")
    if isinstance(idea, str) and idea.strip():
        return idea.strip()[:40]
    opened = entry.get("open")
    if isinstance(opened, Mapping) and isinstance(opened.get("concept"), str) and opened["concept"]:
        return f"卡在 {concepts.label(opened['concept'])}"
    return "没做完"


def _coach_text(lines: list[str], limit: int) -> str | None:
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1
    if not kept:
        return lines[0][:limit] if lines else None
    return "\n".join(kept) + ("\n…" if len(kept) < len(lines) else "")
