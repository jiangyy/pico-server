import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from picopg.replica import ReplicatedRecord, record_id_of
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.domains.telemetry.analysis import evidence_log_id
from picopg.server.domains.learner import LearnerProfiles, due, for_coach, for_course, profile_of
from picopg.server.domains.learner.reducer import Learner

KNOWLEDGE = {
    "version": 2,
    "concepts": [
        {"id": "variable", "label": "变量与赋值", "requires": [], "aliases": ["赋值"]},
        {"id": "for", "label": "for 循环", "requires": ["variable"], "aliases": ["range", "遍历"]},
        {"id": "break", "label": "提前结束与标记", "requires": ["for"], "aliases": ["break"]},
        {"id": "recursion", "label": "递归", "requires": [], "aliases": ["调用栈"]},
    ],
    "courses": {"sudoku": ["for", "break"], "hanoi": ["recursion"]},
    "migrations": {"1": {"loop": "for", "value": "variable"}},
}
PRACTICE = {**KNOWLEDGE, "courses": {**KNOWLEDGE["courses"], "practice-for": ["for"]}}


def evidence(data, at=None, course="sudoku", session="s1"):
    record = {"type": "learning.evidence.recorded", "source": {"session": session, "sequence": 1},
              "subject": {"playgroundId": course, "versionId": "v1"},
              "payload": {"schema": "session.activity", "version": 1, "data": data}}
    if at is not None:
        record["recordedAt"] = at
    return record


def graded(verdict, concepts, at, task="t", **extra):
    return evidence({"kind": "ai.practice", "stage": "graded", "task": task, "verdict": verdict, "concepts": concepts, **extra}, at)


def answer(verdict, concepts, at, **extra):
    return evidence({"kind": "ai.answer", "question": "q", "answer": "a", "verdict": verdict, "concepts": concepts, **extra}, at)


def frozen(value):
    """日志里的数组以 tuple 计算记录 id。"""
    if isinstance(value, dict):
        return {key: frozen(item) for key, item in value.items()}
    return tuple(frozen(item) for item in value) if isinstance(value, list) else value


def rows(profile):
    return {row["concept"]: row for row in profile["concepts"]}


class ProfileRulesTest(unittest.TestCase):
    def test_problem_trace_moves_from_met_to_taught_then_independent(self) -> None:
        profile = profile_of([
            evidence({"kind": "coach.episode", "outcome": "ghost", "gap": "expression", "concept": "for",
                      "method": "explain", "depth": "code", "moves": 1, "waitedMs": 5000},
                     "2026-11-01T10:00:00Z", course="sudoku"),
            evidence({"kind": "coach.episode", "outcome": "hint", "gap": "expression", "concept": "for",
                      "method": "explain", "depth": "explain", "moves": 2, "waitedMs": 3000},
                     "2026-11-01T10:05:00Z", course="sudoku"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True},
                     "2026-11-02T10:00:00Z", course="practice-for"),
        ], {**KNOWLEDGE, "courses": {**KNOWLEDGE["courses"], "practice-for": ["for"]}})
        row = rows(profile)["for"]
        self.assertEqual(row["state"], "independent")
        self.assertEqual(row["anchor"], {"course": "sudoku", "at": "2026-11-01T10:05:00.000Z"})
        self.assertEqual([item["outcome"] for item in row["taught"]], ["ghost", "hint"])
        self.assertEqual(profile["pace"], {
            "waitedMs": 4000,
            "methods": {"explain": {"hint": 1, "total": 2}},
        })
        course_piece = for_course(profile, "practice-for", {**KNOWLEDGE, "courses": {**KNOWLEDGE["courses"], "practice-for": ["for"]}}, datetime.now(timezone.utc))
        self.assertEqual(course_piece["concepts"][0]["state"], "independent", "the course prompt reads the process state")
        self.assertEqual(course_piece["concepts"][0]["anchor"], {"course": "sudoku", "at": "2026-11-01T10:05:00.000Z"})

    def test_the_coach_reads_only_this_course_and_only_a_short_slice(self) -> None:
        knowledge = {**KNOWLEDGE, "courses": {**KNOWLEDGE["courses"], "practice-for": ["for"]}}
        history = [
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for", "method": "explain", "depth": "explain", "moves": 2},
                     "2026-11-01T10:00:00Z", course="sudoku"),
            evidence({"kind": "coach.episode", "outcome": "ghost", "concept": "recursion"}, "2026-11-01T10:10:00Z", course="sudoku"),
            evidence({"kind": "problem.ended", "outcome": "unfinished", "idea": "先把上面的盘子移走"},
                     "2026-11-01T11:00:00Z", course="practice-for"),
        ]
        text = for_coach(profile_of(history, knowledge), "practice-for", knowledge)
        self.assertIn("· for 循环：教过（sudoku · 讲清原理 · 照提示改对）", text)
        self.assertIn("· 这门课上次没做完：先把上面的盘子移走", text)
        self.assertNotIn("递归", text, "别的课的概念不给")
        self.assertLessEqual(len(text), 600)

    def test_the_coach_slice_is_bounded(self) -> None:
        knowledge = {**KNOWLEDGE, "courses": {**KNOWLEDGE["courses"], "practice-for": ["for"]}}
        history = [evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for", "method": "explain"},
                             "2026-11-01T10:00:00Z", course="sudoku")]
        profile = profile_of(history, knowledge)
        cut = for_coach(profile, "practice-for", knowledge, limit=20)
        self.assertEqual(len(cut), 20, "画像长了就截断")
        self.assertTrue(cut.startswith("· for 循环"))
        self.assertIsNone(for_coach(profile, "hanoi", knowledge), "本课没有过程状态时不给画像")

    def test_ghost_answer_and_same_course_solution_do_not_count_as_independent(self) -> None:
        history = [
            evidence({"kind": "coach.episode", "outcome": outcome, "concept": "recursion", "method": "answer"},
                     f"2026-11-01T10:0{index}:00Z", course="hanoi")
            for index, outcome in enumerate(("ghost", "answer"))
        ]
        history.append(evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-01T11:00:00Z", course="hanoi"))
        self.assertEqual(rows(profile_of(history, KNOWLEDGE))["recursion"]["state"], "met")

    def test_a_later_struggle_moves_independent_back_to_the_taught_state(self) -> None:
        knowledge = {**KNOWLEDGE, "courses": {**KNOWLEDGE["courses"], "practice-for": ["for"]}}
        history = [
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for"}, "2026-11-01T10:00:00Z"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-02T10:00:00Z", course="practice-for"),
            evidence({"kind": "coach.episode", "outcome": "self", "concept": "for"}, "2026-11-03T10:00:00Z", course="hanoi"),
        ]
        self.assertEqual(rows(profile_of(history, knowledge))["for"]["state"], "taught")

    def test_a_student_who_never_got_stuck_is_independent_from_the_course_verdict(self) -> None:
        solved = evidence({"kind": "run.finished", "status": "ok", "returncode": 0, "error": None, "solved": True},
                          "2026-11-02T10:00:00Z", course="hanoi")
        row = rows(profile_of([solved], KNOWLEDGE))["recursion"]
        self.assertEqual((row["state"], row["status"]), ("independent", "solid"), "no AI was there, the course says it is solved")
        self.assertEqual(row["anchor"], {"course": "hanoi", "at": "2026-11-02T10:00:00.000Z"})
        self.assertEqual(row["reviewDue"], "2026-11-03T10:00:00.000Z")
        for data in ({"kind": "run.finished", "status": "ok", "solved": False}, {"kind": "run.finished", "status": "ok"}):
            self.assertNotIn("recursion", rows(profile_of([evidence(data, "2026-11-02T10:00:00Z", course="hanoi")], KNOWLEDGE)))

    def test_the_coachs_problem_summary_is_not_a_verdict(self) -> None:
        ended = evidence({"kind": "problem.ended", "outcome": "solved", "attempts": 1}, "2026-11-02T10:00:00Z", course="hanoi")
        self.assertNotIn("recursion", rows(profile_of([ended], KNOWLEDGE)), "running the starter the coach saw as solved proves nothing")

    def test_a_course_where_the_coach_taught_it_does_not_count_even_from_the_course_verdict(self) -> None:
        history = [
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "recursion"}, "2026-11-01T10:00:00Z", course="hanoi"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-01T10:10:00Z", course="hanoi"),
        ]
        self.assertEqual(rows(profile_of(history, KNOWLEDGE))["recursion"]["state"], "taught")

    def test_getting_stuck_after_solving_alone_takes_independence_back(self) -> None:
        history = [
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-01T10:00:00Z", course="practice-for"),
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for"}, "2026-11-02T10:00:00Z", course="sudoku"),
        ]
        self.assertEqual(rows(profile_of(history, PRACTICE))["for"]["state"], "taught")
        later = evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-03T10:00:00Z", course="practice-for")
        self.assertEqual(rows(profile_of([*history, later], PRACTICE))["for"]["state"], "independent")

    def test_a_solved_run_closes_an_unfinished_problem_in_any_arrival_order(self) -> None:
        unfinished = evidence({"kind": "problem.ended", "outcome": "unfinished", "attempts": 3}, "2026-11-01T10:00:00Z", course="hanoi")
        solved = evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-02T10:00:00Z", course="hanoi")
        self.assertEqual(profile_of([unfinished, solved], KNOWLEDGE)["unfinished"], [])
        self.assertEqual(profile_of([solved, unfinished], KNOWLEDGE)["unfinished"], [])

    def test_lacks_are_mapped_to_concepts_and_unknown_ones_are_kept(self) -> None:
        profile = profile_of([
            evidence({"kind": "coach.lacks", "lacks": [
                {"what": "不知道 range 的终点", "seen": ["range(n - 1)"]},
                {"what": "没想到先画一张图", "seen": []},
            ]}, "2026-11-01T10:00:00Z"),
            evidence({"kind": "coach.lacks", "lacks": [
                {"what": "不知道 range 的终点", "seen": ["range(n)"]},
            ]}, "2026-11-02T10:00:00Z", course="hanoi"),
        ], KNOWLEDGE)
        self.assertEqual(rows(profile)["for"]["state"], "met")
        self.assertEqual(rows(profile)["for"]["lacks"], [{
            "what": "不知道 range 的终点", "count": 2, "course": "hanoi",
            "last": "2026-11-02T10:00:00.000Z", "seen": ["range(n)"],
        }])
        self.assertEqual(profile["lacks"], [{
            "what": "没想到先画一张图", "count": 1, "course": "sudoku",
            "last": "2026-11-01T10:00:00.000Z", "seen": [],
        }])

    def test_latest_problem_per_course_is_unfinished_until_a_later_solution(self) -> None:
        unfinished = evidence({
            "kind": "problem.ended", "outcome": "unfinished", "idea": "先递归搬上面的盘子", "attempts": 3,
            "activeMs": 42_000, "open": {"concept": "recursion", "gap": "plan", "method": "demo", "depth": "explain", "moves": 2},
        }, "2026-11-01T10:00:00Z", course="hanoi")
        solved = evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-02T10:00:00Z", course="hanoi")
        self.assertEqual(profile_of([unfinished], KNOWLEDGE)["unfinished"], [{
            "course": "hanoi", "at": "2026-11-01T10:00:00.000Z", "idea": "先递归搬上面的盘子",
            "attempts": 3, "activeMs": 42_000,
            "open": {"concept": "recursion", "gap": "plan", "method": "demo", "depth": "explain", "moves": 2},
        }])
        self.assertEqual(profile_of([solved, unfinished], KNOWLEDGE)["unfinished"], [], "late-arriving older evidence cannot reopen it")

    def test_problem_trace_is_independent_of_device_arrival_order(self) -> None:
        knowledge = {**KNOWLEDGE, "courses": {**KNOWLEDGE["courses"], "practice-for": ["for"]}}
        first = evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for", "method": "explain"},
                         "2026-11-01T10:00:00Z")
        later = evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-02T10:00:00Z", course="practice-for")
        self.assertEqual(profile_of([first, later], knowledge), profile_of([later, first], knowledge))

    def test_coach_episodes_count_per_concept_without_changing_mastery(self) -> None:
        profile = profile_of([
            evidence({"kind": "coach.episode", "outcome": "resolved", "gap": "base", "concept": "recursion", "target": "if n == 0"}, course="hanoi"),
            evidence({"kind": "coach.episode", "outcome": "superseded", "gap": "base", "concept": "recursion", "target": "x"}, course="hanoi"),
            evidence({"kind": "coach.episode", "outcome": "resolved", "gap": "base", "target": "no concept"}, course="hanoi"),
            evidence({"kind": "coach.episode", "outcome": "from.a.newer.client", "concept": "recursion"}, course="hanoi"),
        ], KNOWLEDGE)
        row = rows(profile)["recursion"]
        self.assertEqual(row["coached"], {"resolved": 1, "superseded": 1})
        self.assertEqual(row["status"], "learning")
        self.assertEqual(profile["misconceptions"], [])

    def test_times_from_devices_are_normalized_and_bad_ones_do_not_break_the_profile(self) -> None:
        profile = profile_of([
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for"}, "2026-11-01T18:00:00+08:00"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-01T11:00:00Z", course="practice-for"),
            graded("pass", ["break"], "not a time"),
        ], PRACTICE)
        found = rows(profile)
        # +08:00 的 18 点是 UTC 10 点：排在 11 点那次独立做对之前，复习从 11 点算起。
        self.assertEqual(found["for"]["status"], "solid")
        self.assertEqual(found["for"]["reviewDue"], "2026-11-02T11:00:00.000Z")
        self.assertEqual(profile["lastActive"], "2026-11-01T11:00:00.000Z")
        self.assertNotIn("reviewDue", found["break"], "no usable time, no review date, and no crash")
        self.assertEqual(due(profile, datetime(2026, 11, 3, tzinfo=timezone.utc)), ["for"])

    def test_each_more_course_solved_alone_spaces_the_review_further(self) -> None:
        knowledge = {**PRACTICE, "courses": {**PRACTICE["courses"], "loops": ["for"]}}
        history = [
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for"}, "2026-10-01T10:00:00Z"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-10-02T10:00:00Z", course="practice-for"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-10-05T10:00:00Z", course="loops"),
        ]
        self.assertEqual(rows(profile_of(history, knowledge))["for"]["reviewDue"], "2026-10-08T10:00:00.000Z", "two courses: three days")

    def test_a_course_sees_only_its_own_due_reviews(self) -> None:
        knowledge = {**PRACTICE, "courses": {**PRACTICE["courses"], "hanoi-2": ["recursion"]}}
        profile = profile_of([
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "recursion"}, "2026-11-01T10:00:00Z", course="hanoi"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-01T11:00:00Z", course="hanoi-2"),
        ], knowledge)
        later = datetime(2026, 11, 5, tzinfo=timezone.utc)
        self.assertEqual(for_course(profile, "hanoi", knowledge, later)["due"], ["recursion"])
        self.assertEqual(for_course(profile, "sudoku", knowledge, later)["due"], [])

    def test_ai_judgments_never_make_a_concept_solid(self) -> None:
        profile = profile_of([
            evidence({"kind": "script.step", "script": "x", "step": 0, "concepts": ["variable"]}),
            graded("pass", ["for"], "2026-11-01T10:00:00Z"),
            answer("pass", ["for"], "2026-11-01T11:00:00Z"),
            graded("pass", ["break"], "2026-11-01T10:00:00Z"),
            graded("fail", ["break"], "2026-11-01T12:00:00Z"),
        ], KNOWLEDGE)
        found = rows(profile)
        self.assertEqual(found["variable"]["status"], "learning", "only seen in a lesson")
        self.assertEqual(found["for"]["status"], "learning", "the model saying pass twice is not mastery")
        self.assertNotIn("reviewDue", found["for"])
        self.assertEqual(found["break"]["status"], "shaky", "the latest judgment failed")
        self.assertEqual([row["concept"] for row in profile["concepts"]], ["break", "for", "variable"], "weakest first")
        self.assertEqual(due(profile, datetime(2026, 11, 3, tzinfo=timezone.utc)), [])

    def test_a_later_ai_failure_still_marks_a_solid_concept_shaky(self) -> None:
        history = [
            evidence({"kind": "coach.episode", "outcome": "hint", "concept": "for"}, "2026-11-01T10:00:00Z"),
            evidence({"kind": "run.finished", "status": "ok", "solved": True}, "2026-11-02T10:00:00Z", course="practice-for"),
        ]
        self.assertEqual(rows(profile_of(history, PRACTICE))["for"]["status"], "solid")
        history.append(answer("fail", ["for"], "2026-11-03T10:00:00Z"))
        self.assertEqual(rows(profile_of(history, PRACTICE))["for"]["status"], "shaky", "weak signals can still lower it")

    def test_predictions_alone_never_make_a_concept_solid(self) -> None:
        right = evidence({"kind": "script.prediction", "script": "x", "step": 1, "choice": 0, "correct": True, "concepts": ["for"]})
        wrong = evidence({"kind": "script.prediction", "script": "x", "step": 1, "choice": 1, "correct": False, "concepts": ["break"]})
        found = rows(profile_of([right, right, right, wrong, wrong], KNOWLEDGE))
        self.assertEqual(found["for"]["status"], "learning")
        self.assertEqual(found["for"]["predictions"], {"correct": 3, "total": 3})
        self.assertEqual(found["break"]["status"], "shaky", "two wrong predictions out of two")

    def test_a_repeated_misconception_marks_the_concept_shaky(self) -> None:
        profile = profile_of([
            answer("partial", ["break"], "2026-11-01T10:00:00Z", misconception="break-inner-only"),
            graded("pass", ["break"], "2026-11-01T11:00:00Z"),
            answer("fail", ["break"], "2026-11-01T12:00:00Z", misconception="break-inner-only"),
            answer("pass", ["break"], "2026-11-01T13:00:00Z"),
        ], KNOWLEDGE)
        self.assertEqual(rows(profile)["break"]["status"], "shaky", "passing again does not hide a misconception seen twice")
        self.assertEqual(profile["misconceptions"], [
            {"id": "break-inner-only", "concepts": ["break"], "count": 2, "course": "sudoku", "last": "2026-11-01T12:00:00.000Z"},
        ])

    def test_old_concept_ids_migrate_and_unknown_ones_drop(self) -> None:
        found = rows(profile_of([graded("pass", ["loop", "motion"], "2026-11-01T10:00:00Z")], KNOWLEDGE))
        self.assertEqual(list(found), ["for"])

    def test_questions_take_their_concept_from_the_lesson_step_or_their_words(self) -> None:
        profile = profile_of([
            evidence({"kind": "script.step", "script": "hanoi", "step": 3, "concepts": ["recursion"]}, course="hanoi"),
            evidence({"kind": "ai.question", "text": "这里为什么又调用一次？", "script": {"id": "hanoi", "step": 3}}, course="hanoi"),
            evidence({"kind": "ai.question", "text": "range 停在哪？", "script": None}),
            evidence({"kind": "ai.question", "text": "for i in x", "explain": True, "lines": [1, 1], "script": None}),
        ], KNOWLEDGE)
        found = rows(profile)
        self.assertEqual(found["recursion"]["questions"], 1)
        self.assertEqual(found["for"]["questions"], 1, "range is an alias of for; the explain request names no concept")
        self.assertEqual((profile["habits"]["questions"], profile["habits"]["explains"]), (2, 1))

    def test_habits_and_open_practice(self) -> None:
        profile = profile_of([
            evidence({"kind": "ai.practice", "stage": "assigned", "task": "打印 1 到 5", "concepts": ["for"]}),
            graded("fail", ["for"], "2026-11-01T10:00:00Z", task="打印 1 到 5", attempt=1, asked=2),
            graded("pass", ["for"], "2026-11-01T10:05:00Z", task="打印 1 到 5", attempt=2, asked=0),
            evidence({"kind": "ai.practice", "stage": "assigned", "task": "倒着打印", "concepts": ["for"]}),
            evidence({"kind": "run.finished", "status": "error", "error": {"type": "NameError", "line": 2, "message": "x"}}),
            answer("partial", ["for"], "2026-11-01T11:00:00Z"),
        ], KNOWLEDGE)
        habits = profile["habits"]
        self.assertEqual((habits["passedPractice"], habits["attemptsToPass"], habits["askedBeforeSubmit"]), (1, 2.0, 1.0))
        self.assertEqual(habits["errors"], {"NameError": 1})
        self.assertEqual(habits["answers"], {"partial": 1})
        self.assertEqual(profile["open"], [{"task": "倒着打印", "course": "sudoku", "concepts": ["for"]}])

    def test_the_course_slice_keeps_its_concepts_and_weak_prerequisites(self) -> None:
        profile = profile_of([
            answer("fail", ["variable"], "2026-11-01T10:00:00Z", misconception="assignment-is-equation"),
            graded("pass", ["for"], "2026-11-01T10:00:00Z"),
            graded("pass", ["recursion"], "2026-11-01T10:00:00Z", course="hanoi"),
        ], KNOWLEDGE)
        piece = for_course(profile, "sudoku", KNOWLEDGE, datetime(2026, 11, 2, tzinfo=timezone.utc))
        self.assertEqual(sorted(row["concept"] for row in piece["concepts"]), ["for", "variable"],
                         "the shaky prerequisite of for comes along; another course's concept does not")
        self.assertEqual([entry["id"] for entry in piece["misconceptions"]], ["assignment-is-equation"])


class BoundedLearnerTest(unittest.TestCase):
    def test_distilled_trace_memory_is_bounded(self) -> None:
        knowledge = {**KNOWLEDGE, "courses": {f"course-{index}": ["for"] for index in range(100)}}
        learner = Learner(knowledge)
        for index in range(1000):
            course = f"course-{index % 100}"
            at = f"2026-11-{index % 28 + 1:02d}T{index % 24:02d}:{index % 60:02d}:00Z"
            learner.feed(evidence({
                "kind": "coach.episode", "outcome": "hint", "concept": "for", "method": "explain",
                "waitedMs": index,
            }, at, course=course))
            learner.feed(evidence({"kind": "coach.lacks", "lacks": [{"what": f"range gap {index}", "seen": []}]}, at, course=course))
            learner.feed(evidence({"kind": "problem.ended", "outcome": "unfinished"}, at, course=course))
        self.assertLessEqual(len(learner.states["for"].encounters), 50)
        self.assertEqual(len(learner.states["for"].teaching), 3)
        self.assertEqual(len(learner.lacks), 200)
        self.assertEqual(len(learner.waits), 200)
        self.assertEqual(len(learner.problems), 50)

    def test_memory_stays_bounded_however_long_a_student_learns(self) -> None:
        learner = Learner(KNOWLEDGE)
        for index in range(10_000):
            at = f"2026-11-01T{index % 24:02d}:{index % 60:02d}:00Z"
            learner.feed(evidence({"kind": "script.step", "script": "x", "step": index, "concepts": ["for"]}, session=f"s{index}"))
            learner.feed(answer("pass" if index % 3 else "fail", ["for"], at))
            learner.feed(evidence({"kind": "ai.practice", "stage": "assigned", "task": f"t{index}", "concepts": ["for"]}))
        self.assertLessEqual(len(learner.states["for"].outcomes), 10)
        self.assertLessEqual(len(learner.steps), 200)
        self.assertLessEqual(len(learner.open_practice), 50)
        self.assertEqual(len(learner.recent(1000)), 100)
        self.assertEqual(rows(learner.profile())["for"]["answers"], {"pass": 6666, "fail": 3334}, "counts stay exact")

    def test_devices_can_be_read_in_any_order(self) -> None:
        laptop = [graded("pass", ["for"], "2026-11-01T10:00:00Z"), answer("pass", ["for"], "2026-11-01T12:00:00Z")]
        phone = [graded("fail", ["for"], "2026-11-01T11:00:00Z")]
        self.assertEqual(profile_of(laptop + phone, KNOWLEDGE), profile_of(phone + laptop, KNOWLEDGE))
        self.assertEqual(rows(profile_of(laptop + phone, KNOWLEDGE))["for"]["status"], "learning", "the 11:00 failure sits between the passes")


class LearnerProfilesTest(unittest.TestCase):
    def test_profiles_read_every_device_and_cache_until_new_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = FileReplicaLogStore(Path(temporary))
            heads = {}

            def append(device, data, principal="student"):
                log = evidence_log_id(principal, device)
                data = frozen(data)
                record = ReplicatedRecord(record_id_of(log, heads.get(log), (), data), log, heads.get(log), (), data)
                self.assertEqual(store.append(log, heads.get(log), (record,)).kind, "accepted")
                heads[log] = record.position

            append("laptop", graded("pass", ["for"], "2026-11-01T10:00:00Z"))
            append("phone", graded("fail", ["for"], "2026-11-01T11:00:00Z"))
            append("laptop", graded("pass", ["break"], "2026-11-01T09:00:00Z"), principal="other")
            profiles = LearnerProfiles(store, lambda: KNOWLEDGE)
            first = profiles.profile("student")
            self.assertEqual(rows(first)["for"]["practice"], {"pass": 1, "fail": 1}, "both devices count")
            self.assertEqual(rows(first)["for"]["status"], "shaky", "merged by time: the phone's failure is the latest")
            self.assertNotIn("break", rows(first), "another student's evidence stays out")
            self.assertIs(profiles.profile("student"), first, "nothing new: the cached profile is reused")
            append("laptop", graded("pass", ["for"], "2026-11-01T12:00:00Z"))
            self.assertEqual(rows(profiles.profile("student"))["for"]["status"], "learning", "one pass after a failure is not mastery yet")
            self.assertEqual(profiles.profile("nobody")["concepts"], [])

            # 增量读到的与从头算的一样；学生被挤出内存后再用到时从头重建，结果不变。
            for index in range(300):
                append("phone", answer("fail" if index % 7 == 0 else "pass", ["for", "break"], f"2026-11-02T{index // 60:02d}:{index % 60:02d}:00Z"))
                if index % 50 == 0:
                    profiles.profile("student")
            fresh = LearnerProfiles(store, lambda: KNOWLEDGE)
            self.assertEqual(profiles.profile("student"), fresh.profile("student"))
            small = LearnerProfiles(store, lambda: KNOWLEDGE, students=1)
            before = small.profile("student")
            small.profile("other")
            self.assertEqual(list(small.entries), ["other"])
            self.assertEqual(small.profile("student"), before)
            self.assertEqual(len(small.activity("student")), 100)

    def test_evidence_that_cannot_be_read_is_skipped_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = FileReplicaLogStore(Path(temporary))
            log = evidence_log_id("student", "laptop")
            solved = {"kind": "run.finished", "solved": True}
            for data in (
                answer("pass", ["for"], "2026-11-01T10:00:00Z"),
                evidence({"kind": "coach.episode", "outcome": [], "concept": "for"}, "2026-11-01T11:00:00Z"),
                evidence(solved, "0001-01-01T00:00:00+01:00"),
                evidence(solved, "9999-12-31T23:00:00Z"),
                answer("pass", ["for"], "2026-11-01T12:00:00Z"),
            ):
                head = store.head(log)
                store.append(log, head, (ReplicatedRecord(record_id_of(log, head, (), frozen(data)), log, head, (), frozen(data)),))
            profiles = LearnerProfiles(store, lambda: KNOWLEDGE)
            feed, broken = Learner.feed, []

            def fails_once(learner, record):
                if not broken and record["payload"]["data"]["kind"] == "coach.episode":
                    broken.append(record)
                    raise TypeError("unexpected shape")
                feed(learner, record)

            with mock.patch.object(Learner, "feed", fails_once), self.assertLogs("picopg.server", "ERROR"):
                profiles.profile("student")
            self.assertEqual(rows(profiles.profile("student"))["for"]["answers"], {"pass": 2}, "nothing is counted twice")
            self.assertEqual(LearnerProfiles(store, lambda: KNOWLEDGE).profile("student"), profiles.profile("student"))


if __name__ == "__main__":
    unittest.main()
