"""学生画像：对学习证据的纯函数汇总。规则确定、可以随时重算，不调用模型。

证据只记发生了什么；这里按知识地图把它们汇总到概念上。强证据（练习批改、回答判定、预测题）决定掌握状态，
弱证据（看过讲稿、提过问题）只说明接触过。概念 id 从不复用，所以旧证据按地图的 migrations 换算到现在的 id。
"""

from __future__ import annotations

from bisect import insort
from collections import Counter, OrderedDict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from picopg.server.common.validation import client_instant, is_int

# 掌握后的复习间隔（天）：每多通过一次，间隔拉长一档。
REVIEW_DAYS = (1, 3, 7, 14, 30)
MISCONCEPTIONS_KEPT = 8
OPEN_KEPT = 3
# 累加器的上限：每个概念最近几次强证据、记住的讲稿步骤、在跟踪的练习、给老师看的交互。
OUTCOMES_KEPT = 10
STEPS_KEPT = 200
OPEN_TRACKED = 50
ACTIVITY_KEPT = 100
TEACHING_KEPT = 3
LACKS_KEPT = 5
LACK_EVENTS_KEPT = 200
PACE_KEPT = 200
COURSES_TRACKED = 50
ACTIVITY_KINDS = ("ai.question", "ai.answer", "ai.practice", "script.prediction")
EPISODE_OUTCOMES = {
    "self": "self", "hint": "hint", "ghost": "ghost", "answer": "answer", "left": "left",
    "resolved": "hint", "superseded": "left",
}
COACH_METHODS = ("locate", "explain", "recall", "demo", "answer")
# 助教的提示词读的那一片过程画像：只给结论，不给整份画像。
COACH_LIMIT = 600
COACH_STATES = {"met": "碰到过", "taught": "教过", "independent": "独立用对过"}
COACH_OUTCOMES = {"self": "自己改对", "hint": "照提示改对", "ghost": "接受 ghost", "answer": "要了答案", "left": "没解开"}
COACH_METHOD_TEXT = {"locate": "指出位置", "explain": "讲清原理", "recall": "指回写过的代码", "demo": "演示", "answer": "给出改法"}
# 过程状态排在前面的先说：自己用过的比教过的更要紧。
_COACH_RANK = {"independent": 0, "taught": 1, "met": 2}

EventKey = tuple[str, str, int]


class Concepts:
    """知识地图里的概念：换算旧 id，按别名把学生原话对应到概念。没有地图时原样使用证据里的 id。"""

    def __init__(self, knowledge: Mapping[str, object] | None) -> None:
        self.version = knowledge.get("version", 0) if knowledge and is_int(knowledge.get("version")) else 0
        items = [item for item in (knowledge or {}).get("concepts", []) if isinstance(item, Mapping)]
        self.labels = {str(item["id"]): str(item.get("label", item["id"])) for item in items}
        self.requires = {str(item["id"]): [str(other) for other in item.get("requires", [])] for item in items}
        self.courses = {str(key): [str(item) for item in value] for key, value in (knowledge or {}).get("courses", {}).items()}
        # 课程包写的地图：只认按版本号编排的改名表，写坏的条目忽略，不让一门课拖垮所有学生的画像。
        migrations = (knowledge or {}).get("migrations", {})
        migrations = migrations if isinstance(migrations, Mapping) else {}
        self.renames = [migrations[key] for key in sorted((key for key in migrations if str(key).isdigit()), key=int) if isinstance(migrations[key], Mapping)]
        # 一个字的别名（如 =、%）太容易误中，不用来匹配。
        self.words = [
            (word.lower(), str(item["id"]))
            for item in items for word in (str(item.get("label", "")), *item.get("aliases", [])) if len(word) >= 2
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


@dataclass
class _Concept:
    seen: int = 0
    questions: int = 0
    practice: Counter[str] = field(default_factory=Counter)
    answers: Counter[str] = field(default_factory=Counter)
    predicted: int = 0
    predicted_right: int = 0
    # 最近几次 AI 判定与预测题的结论，按时间排列：(时间, 结论)。只留最近 OUTCOMES_KEPT 条；它们只能说明不牢，不能说明学会。
    outcomes: list[tuple[str, str]] = field(default_factory=list)
    misconceptions: Counter[str] = field(default_factory=Counter)
    # 助教在这个概念上带过的卡点：学生解开了（resolved），还是助教转去讲别的了（superseded）。
    coached: Counter[str] = field(default_factory=Counter)
    # 每门课第一次与最近一次暴露这个卡点；跨设备乱序到达时仍按事实时间比较。
    encounters: dict[str, tuple[EventKey, EventKey]] = field(default_factory=dict)
    # 每门课第一次与最近一次经课程判定做对；助教没在那门课里教过它、且晚于别处的卡点，才算“自己会了”。
    solved: dict[str, tuple[EventKey, EventKey]] = field(default_factory=dict)
    # 最近三次助教介入；完整计数仍在 coached。
    teaching: list[tuple[EventKey, dict[str, object]]] = field(default_factory=list)
    first_taught: tuple[EventKey, str] | None = None

    def outcome(self, verdict: str, at: str | None) -> None:
        # 多台设备的证据到达顺序不定：按时间插入，同一时间的保持到达顺序。
        insort(self.outcomes, (at or "", verdict), key=lambda item: item[0])
        del self.outcomes[:-OUTCOMES_KEPT]

    def encounter(self, course: str, key: EventKey, taught: bool = False) -> None:
        first, last = self.encounters.get(course, (key, key))
        self.encounters[course] = (min(first, key), max(last, key))
        _trim_courses(self.encounters)
        if taught and (self.first_taught is None or key < self.first_taught[0]):
            self.first_taught = (key, course)

    def solved_course(self, course: str, key: EventKey) -> None:
        first, last = self.solved.get(course, (key, key))
        self.solved[course] = (min(first, key), max(last, key))
        _trim_courses(self.solved)


class Learner:
    """一个学生的画像累加器：证据一条条喂进来，占用的内存有上限，随时可以取出画像。

    同一台设备的证据要按日志顺序喂（讲稿步骤与随后的提问、练习的布置与批改有先后）；不同设备之间的先后无关。
    """

    def __init__(self, knowledge: Mapping[str, object] | None) -> None:
        self.concepts = Concepts(knowledge)
        self.states: dict[str, _Concept] = {}
        self.misconceptions: dict[str, dict[str, object]] = {}
        self.steps: OrderedDict[tuple[str, str, int], list[str]] = OrderedDict()
        self.open_practice: OrderedDict[str, dict[str, object]] = OrderedDict()
        self.activity: deque[dict[str, object]] = deque(maxlen=ACTIVITY_KEPT)
        self.lacks: list[tuple[EventKey, str, str, tuple[str, ...], tuple[str, ...]]] = []
        self.problems: dict[str, tuple[EventKey, dict[str, object]]] = {}
        self.waits: list[tuple[EventKey, int]] = []
        self.methods: dict[str, Counter[str]] = {}
        self.last_active: str | None = None
        self.counts: Counter[str] = Counter()
        self.answers: Counter[str] = Counter()
        self.predictions: Counter[str] = Counter()
        self.errors: Counter[str] = Counter()
        self.attempts = [0, 0]
        self.asked = [0, 0]

    def state(self, concept: str) -> _Concept:
        return self.states.setdefault(concept, _Concept())

    def feed(self, record: Mapping[str, object]) -> None:
        payload = record.get("payload")
        if not isinstance(payload, Mapping) or payload.get("schema") != "session.activity" or payload.get("version") != 1:
            return
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return
        # 设备写的时间：规范成固定宽度的 UTC，之后的比较、排序与复习时间都按它；格式不对就当没有时间。
        at = client_instant(record.get("recordedAt"))
        self.last_active = max(self.last_active or "", at or "") or None
        subject = record.get("subject") if isinstance(record.get("subject"), Mapping) else {}
        course = str(subject.get("playgroundId", ""))
        source = record.get("source")
        session = str(source.get("session", "")) if isinstance(source, Mapping) else ""
        sequence = source.get("sequence") if isinstance(source, Mapping) else None
        key = (at or "", session, sequence if is_int(sequence) else -1)
        kind = data.get("kind")
        if kind in ACTIVITY_KINDS:
            self.activity.append({"at": at, "course": course or None, **data})
        found = self.concepts.ids(data.get("concepts"))
        if kind == "script.step":
            self._remember(self.steps, (session, str(data.get("script")), _int(data.get("step"))), found, STEPS_KEPT)
            for concept in found:
                self.state(concept).seen += 1
        elif kind == "script.prediction" and isinstance(data.get("correct"), bool):
            self.predictions["correct" if data["correct"] else "wrong"] += 1
            for concept in found:
                item = self.state(concept)
                item.predicted += 1
                item.predicted_right += data["correct"]
                item.outcome("pass" if data["correct"] else "fail", at)
        elif kind == "ai.question":
            self.counts["explains" if data.get("explain") is True else "questions"] += 1
            # 讲稿正在讲的那一步说明问题在问什么；不在讲稿里时按学生的原话对应概念。
            where = data.get("script") if isinstance(data.get("script"), Mapping) else None
            context = self.steps.get((session, str(where.get("id")), _int(where.get("step")))) if where else None
            for concept in context or self.concepts.mentioned(str(data.get("text", ""))):
                self.state(concept).questions += 1
        elif kind == "ai.answer":
            self.answers[str(data.get("verdict", "unjudged"))] += 1
            self._judged(found, data, at, course, "answer")
        elif kind == "ai.practice" and data.get("stage") == "assigned":
            self._remember(self.open_practice, str(data.get("task", "")), {"task": data.get("task"), "course": course, "concepts": found}, OPEN_TRACKED)
        elif kind == "ai.practice" and data.get("stage") == "graded":
            self._judged(found, data, at, course, "practice")
            if data.get("verdict") == "pass":
                self.open_practice.pop(str(data.get("task", "")), None)
                self.counts["passedPractice"] += 1
                if is_int(data.get("attempt")):
                    self.attempts = [self.attempts[0] + data["attempt"], self.attempts[1] + 1]
            if is_int(data.get("asked")):
                self.asked = [self.asked[0] + data["asked"], self.asked[1] + 1]
        elif kind == "coach.episode" and data.get("outcome") in EPISODE_OUTCOMES:
            concept = self.concepts.id(data.get("concept"))
            if concept is not None:
                raw = str(data["outcome"])
                outcome = EPISODE_OUTCOMES[raw]
                item = self.state(concept)
                item.coached[raw] += 1
                item.encounter(course, key, outcome == "hint")
                taught = {"course": course, "outcome": outcome, "at": at}
                for field_name in ("method", "depth", "moves"):
                    value = data.get(field_name)
                    if isinstance(value, str) or is_int(value):
                        taught[field_name] = value
                insort(item.teaching, (key, taught), key=lambda entry: entry[0])
                del item.teaching[:-TEACHING_KEPT]
                method = data.get("method")
                if method in COACH_METHODS:
                    self.methods.setdefault(method, Counter())[outcome] += 1
                waited = data.get("waitedMs")
                if is_int(waited) and waited >= 0:
                    insort(self.waits, (key, waited), key=lambda entry: entry[0])
                    del self.waits[:-PACE_KEPT]
        elif kind == "coach.lacks" and isinstance(data.get("lacks"), (list, tuple)):
            for raw in data["lacks"]:
                if not isinstance(raw, Mapping) or not isinstance(raw.get("what"), str) or not raw["what"].strip():
                    continue
                what = raw["what"].strip()
                seen = tuple(str(piece) for piece in raw.get("seen", []) if isinstance(piece, str)) if isinstance(raw.get("seen"), (list, tuple)) else ()
                concepts = tuple(self.concepts.mentioned(what))
                insort(self.lacks, (key, course, what, seen, concepts), key=lambda entry: entry[0])
                del self.lacks[:-LACK_EVENTS_KEPT]
                for concept in concepts:
                    self.state(concept).encounter(course, key)
        elif kind == "problem.ended" and data.get("outcome") in ("solved", "unfinished"):
            self._ended(course, key, _problem(data, course, at))
            if data.get("outcome") == "solved":
                self._solved(course, key)
        elif kind == "run.finished":
            error = data.get("error")
            if data.get("status") == "error" and isinstance(error, Mapping) and isinstance(error.get("type"), str):
                self.errors[error["type"]] += 1
            # 课程自己的判定，学生在自己的代码上跑出来的；不管有没有 AI 在场。
            if data.get("solved") is True:
                self._solved(course, key)
                self._ended(course, key, {"course": course, "at": at, "outcome": "solved"})

    def _ended(self, course: str, key: EventKey, problem: dict[str, object]) -> None:
        """每门课只留时间最晚的那次结束：晚到的旧记录不会把做对的题重新打开。"""
        current = self.problems.get(course)
        if current is None or key > current[0]:
            self.problems[course] = (key, problem)
            if len(self.problems) > COURSES_TRACKED:
                oldest = min(self.problems, key=lambda found: self.problems[found][0])
                del self.problems[oldest]

    def _solved(self, course: str, key: EventKey) -> None:
        for concept in self.concepts.courses.get(course, []):
            found = self.concepts.id(concept)
            if found is not None:
                self.state(found).solved_course(course, key)

    def _judged(self, found: list[str], data: Mapping[str, object], at: str | None, course: str, kind: str) -> None:
        verdict = data.get("verdict")
        if verdict not in ("pass", "partial", "fail"):
            return
        for concept in found:
            item = self.state(concept)
            (item.practice if kind == "practice" else item.answers)[str(verdict)] += 1
            item.outcome(str(verdict), at)
        misconception = data.get("misconception")
        if isinstance(misconception, str) and misconception.strip() and verdict != "pass":
            entry = self.misconceptions.setdefault(misconception, {"id": misconception, "concepts": found, "count": 0, "course": course, "last": at})
            entry["count"] = int(entry["count"]) + 1
            if at is not None and (entry["last"] is None or at >= str(entry["last"])):
                entry.update(course=course, last=at)
            for concept in found:
                self.state(concept).misconceptions[misconception] += 1

    @staticmethod
    def _remember(table: OrderedDict, key: object, value: object, limit: int) -> None:
        table[key] = value
        table.move_to_end(key)
        while len(table) > limit:
            table.popitem(last=False)

    def profile(self) -> dict[str, object]:
        rows = []
        for concept, item in self.states.items():
            state, anchor, independent = _process_state(item)
            if state is None and not _visible(item):
                continue
            row = _row(concept, item, self.concepts, independent)
            if state is not None:
                row["state"] = state
            if item.teaching:
                row["taught"] = [dict(value) for _, value in item.teaching]
            if anchor is not None:
                row["anchor"] = {"course": anchor[1], "at": anchor[0][0] or None}
            lacks = _lack_rows(self.lacks, concept)
            if lacks:
                row["lacks"] = lacks
            rows.append(row)
        rows.sort(key=lambda row: (("shaky", "learning", "solid").index(str(row["status"])), str(row["concept"])))
        kept = sorted(self.misconceptions.values(), key=lambda entry: (-int(entry["count"]), str(entry["last"] or "")))[:MISCONCEPTIONS_KEPT]
        return {
            "version": 1,
            "knowledge": self.concepts.version,
            "lastActive": self.last_active,
            "concepts": rows,
            "misconceptions": [dict(entry) for entry in kept],
            "habits": {
                "questions": self.counts["questions"],
                "explains": self.counts["explains"],
                "answers": dict(self.answers),
                "predictions": dict(self.predictions),
                "passedPractice": self.counts["passedPractice"],
                "attemptsToPass": _mean(self.attempts),
                "askedBeforeSubmit": _mean(self.asked),
                "errors": dict(self.errors.most_common(5)),
            },
            "open": list(self.open_practice.values())[-OPEN_KEPT:],
            "lacks": _lack_rows(self.lacks, None),
            "pace": _pace(self.waits, self.methods),
            "unfinished": [
                {name: value for name, value in problem.items() if name != "outcome"}
                for _, problem in sorted(self.problems.values(), key=lambda entry: entry[0], reverse=True)
                if problem["outcome"] == "unfinished"
            ],
        }

    def recent(self, limit: int) -> list[dict[str, object]]:
        """学生主动的交互，最近的在前。"""
        return list(reversed(self.activity))[:limit]


def profile_of(evidence: Iterable[Mapping[str, object]], knowledge: Mapping[str, object] | None) -> dict[str, object]:
    """evidence 是 learning.evidence.recorded 记录；同一台设备的按日志顺序。"""
    learner = Learner(knowledge)
    for record in evidence:
        learner.feed(record)
    return learner.profile()


def _row(concept: str, item: _Concept, concepts: Concepts, independent: list[EventKey]) -> dict[str, object]:
    last = item.outcomes[-1][1] if item.outcomes else None
    if last in ("partial", "fail") \
            or (item.predicted >= 2 and item.predicted_right / item.predicted < 0.5) \
            or any(count >= 2 for count in item.misconceptions.values()):
        status = "shaky"
    # 掌握只有一个来源：经课程判定独立做对，且晚于最近一次卡点。AI 的判定是模型的话，只能让它变不牢。
    elif independent:
        status = "solid"
    else:
        status = "learning"
    row: dict[str, object] = {"concept": concept, "label": concepts.label(concept), "status": status}
    for key, value in (("seen", item.seen), ("questions", item.questions)):
        if value:
            row[key] = value
    if item.practice:
        row["practice"] = dict(item.practice)
    if item.answers:
        row["answers"] = dict(item.answers)
    if item.predicted:
        row["predictions"] = {"correct": item.predicted_right, "total": item.predicted}
    if item.coached:
        row["coached"] = dict(item.coached)
    if item.misconceptions:
        row["misconceptions"] = [name for name, _ in item.misconceptions.most_common(3)]
    times = [at for at, _ in item.outcomes if at]
    if times:
        row["lastPracticed"] = times[-1]
    if status == "solid":
        # 复习间隔看在几门课里独立用对过：用对的课越多，隔得越久；从最近一次算起。
        days = REVIEW_DAYS[min(len(independent) - 1, len(REVIEW_DAYS) - 1)]
        latest = max(independent)[0]
        row["reviewDue"] = client_instant((_parse(latest) + timedelta(days=days)).isoformat())
    return row


def due(profile: Mapping[str, object], now: datetime) -> list[str]:
    """已经掌握、到了复习时间的概念。"""
    return [
        str(row["concept"]) for row in profile.get("concepts", [])
        if isinstance(row, Mapping) and isinstance(row.get("reviewDue"), str) and _parse(row["reviewDue"]) <= now
    ]


def for_course(profile: Mapping[str, object], course: str, knowledge: Mapping[str, object] | None, now: datetime) -> dict[str, object]:
    """课程里的 AI 只需要本课的概念、本课概念不牢的先修、本课的误区与学习习惯。"""
    concepts = Concepts(knowledge)
    own = set(concepts.courses.get(course, []))
    rows = {str(row["concept"]): row for row in profile.get("concepts", []) if isinstance(row, Mapping)}
    weak_requires = {
        required for concept in own for required in concepts.requires.get(concept, [])
        if required not in own and rows.get(required, {}).get("status") == "shaky"
    }
    return {
        "concepts": [
            _course_row(concept, row, own)
            for concept, row in rows.items() if concept in own or concept in weak_requires
        ],
        "misconceptions": [
            entry for entry in profile.get("misconceptions", [])
            if isinstance(entry, Mapping) and (entry.get("course") == course or own & set(entry.get("concepts", [])))
        ],
        "habits": profile.get("habits", {}),
        "due": [concept for concept in due(profile, now) if concept in own or concept in weak_requires],
        "open": [entry for entry in profile.get("open", []) if isinstance(entry, Mapping) and entry.get("course") == course],
        "unfinished": [
            entry for entry in profile.get("unfinished", [])
            if isinstance(entry, Mapping) and entry.get("course") == course
        ],
    }


def _course_row(concept: str, row: Mapping[str, object], own: set[str]) -> dict[str, object]:
    """本课的概念带上过程状态与教学记录；先修概念只留原有的判断。"""
    if concept in own:
        return {name: value for name, value in row.items() if name != "lacks"}
    return {name: value for name, value in row.items() if name not in ("state", "taught", "anchor", "lacks")}


def for_coach(profile: Mapping[str, object], course: str, knowledge: Mapping[str, object] | None, limit: int = COACH_LIMIT) -> str | None:
    """助教读的那一片：本课的概念他以前怎么教的、有没有后来自己用对，还有上次没做完的题。

    只给结论性的几行：别的课的概念不给，原始证据也不给。
    """
    concepts = Concepts(knowledge)
    own = set(concepts.courses.get(course, []))
    rows = {str(row["concept"]): row for row in profile.get("concepts", []) if isinstance(row, Mapping)}
    states = []
    for concept in own:
        row = rows.get(concept)
        if row is None or not isinstance(row.get("state"), str):
            continue
        states.append((_COACH_RANK.get(str(row["state"]), 3), concepts.label(concept), _coach_state(row)))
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
        last = taught[-1] if isinstance(taught, list) and taught and isinstance(taught[-1], Mapping) else {}
        parts = [str(last.get("course", "")), COACH_METHOD_TEXT.get(str(last.get("method", "")), ""), COACH_OUTCOMES.get(str(last.get("outcome", "")), "")]
        detail = " · ".join(part for part in parts if part)
        return f"{text}（{detail}）" if detail else text
    anchor = row.get("anchor")
    if state == "independent" and isinstance(anchor, Mapping) and isinstance(anchor.get("course"), str) and anchor["course"]:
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


def _process_state(item: _Concept) -> tuple[str | None, tuple[EventKey, str] | None, list[EventKey]]:
    """过程状态、第一次学会的锚点，以及独立做对的时间（每门课最近一次）。

    独立做对：课程判定做对，助教在那门课里没在这个概念上开过口，并且晚于别的课里最近一次卡点；从没卡过的，做对就算。
    """
    latest = max((last for _, last in item.encounters.values()), default=None)
    independent = [
        (last, course) for course, (_, last) in item.solved.items()
        if course not in item.encounters and last[0] and (latest is None or (latest[0] and last > latest))
    ]
    if not item.encounters and not independent:
        return None, None, []
    state = "independent" if independent else "taught" if item.first_taught is not None else "met"
    anchors = [] if item.first_taught is None else [item.first_taught]
    for course, (first, last) in item.solved.items():
        if course in item.encounters:
            continue
        prior = [encounter_first for other, (encounter_first, _) in item.encounters.items() if other != course]
        if not prior:
            if first[0]:
                anchors.append((first, course))
            continue
        before = min(prior)
        solved = first if before[0] and first[0] and first > before else last if before[0] and last[0] and last > before else None
        if solved is not None:
            anchors.append((solved, course))
    return state, min(anchors) if anchors else None, [last for last, _ in independent]


def _visible(item: _Concept) -> bool:
    return bool(item.seen or item.questions or item.practice or item.answers or item.predicted or item.outcomes
                or item.misconceptions or item.coached or item.encounters)


def _lack_rows(
    events: list[tuple[EventKey, str, str, tuple[str, ...], tuple[str, ...]]], concept: str | None,
) -> list[dict[str, object]]:
    found: dict[str, tuple[int, tuple[EventKey, str, str, tuple[str, ...], tuple[str, ...]]]] = {}
    for event in events:
        matches = concept in event[4] if concept is not None else not event[4]
        if not matches:
            continue
        count, latest = found.get(event[2], (0, event))
        found[event[2]] = (count + 1, max(latest, event, key=lambda item: item[0]))
    recent = sorted(found.values(), key=lambda entry: entry[1][0], reverse=True)[:LACKS_KEPT]
    return [
        {"what": event[2], "count": count, "course": event[1], "last": event[0][0] or None, "seen": list(event[3])}
        for count, event in recent
    ]


def _pace(waits: list[tuple[EventKey, int]], methods: dict[str, Counter[str]]) -> dict[str, object]:
    values = sorted(value for _, value in waits)
    middle = len(values) // 2
    median = None if not values else values[middle] if len(values) % 2 else round((values[middle - 1] + values[middle]) / 2)
    return {
        "waitedMs": median,
        "methods": {
            method: {"hint": counts["hint"], "total": sum(counts.values())}
            for method, counts in sorted(methods.items()) if sum(counts.values())
        },
    }


def _problem(data: Mapping[str, object], course: str, at: str | None) -> dict[str, object]:
    problem: dict[str, object] = {"course": course, "at": at, "outcome": data["outcome"]}
    for name in ("idea", "attempts", "activeMs"):
        value = data.get(name)
        if isinstance(value, str) or is_int(value):
            problem[name] = value
    opened = data.get("open")
    if isinstance(opened, Mapping):
        problem["open"] = {
            name: value for name in ("concept", "gap", "method", "depth", "moves")
            if isinstance((value := opened.get(name)), str) or is_int(value)
        }
    return problem


def _trim_courses(table: dict[str, tuple[EventKey, EventKey]]) -> None:
    if len(table) > COURSES_TRACKED:
        oldest = min(table, key=lambda course: table[course][1])
        del table[oldest]


def _mean(total_and_count: list[int]) -> float | None:
    total, count = total_and_count
    return round(total / count, 1) if count else None


def _int(value: object) -> int:
    return value if is_int(value) else -1


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
