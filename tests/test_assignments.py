"""Assignments: publish and change Revisions, judge Submissions against them, and the teacher's overview."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from picopg.server.platform.persistence.writer import LogWriter
from picopg.server.domains.ai.prompt import AiServices
from picopg.server.bootstrap.app import PicoPGHttpServer, build_server
from picopg.server.domains.assignments.model import LessonSource
from picopg.server.domains.assignments.protocol import AssignmentError, feed_log_id
from picopg.server.domains.assignments.service import AssignmentConflict, AssignmentNotFound, AssignmentNotSubmittable, AssignmentService
from picopg.server.domains.auth.model import AuthenticatedReplica, PrincipalSession
from picopg.server.domains.classroom.roster import ClassRoster, TeachingDirectory
from picopg.server.platform.persistence.reads import read_all
from picopg.server.domains.drafts.protocol import revision_log_id
from picopg.server.domains.content.releases import PlaygroundRelease
from picopg.server.application.student_submissions import history_value
from picopg.server.domains.submissions.logs import arrival_log
from picopg.server.domains.submissions.reader import SubmissionReader
from picopg.server.domains.submissions.receipt import counted_at
from picopg.server.domains.submissions.worker import SubmissionRequestConsumer
from picopg.server.application.teacher_workspace import assignment_overview
from picopg.replica import ReplicatedRecord, record_id_of
from tests.test_app import _package
from picopg.replica.file_store import FileReplicaLogStore, ReplicaLogFileError

DUE = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
RELEASES = (PlaygroundRelease("hanoi", "v1", "application/zip", "汉诺塔"),)


def _record(log_id, parent, requires, data):
    return ReplicatedRecord(record_id_of(log_id, parent, requires, data), log_id, parent, requires, data)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


class _Tags:
    def accepts(self, playground_id) -> bool:
        return playground_id != "nowhere"

    def create(self, *, idempotency_key, submission_id, playground_id, revision, source) -> str:
        return f"tag-{submission_id}"


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _directory(students=("s1", "s2")) -> TeachingDirectory:
    return TeachingDirectory((ClassRoster("c1", frozenset({"t1"}), frozenset(students)),))


def _submit(store, student: str, assignment_id: str | None, submitted_at: datetime, source: str = "print(1)\n"):
    """在学生的设备上存一版代码并请求提交；返回请求日志。"""
    revisions = revision_log_id(student, "hanoi", "device")
    parent = store.head(revisions)
    revision = _record(revisions, parent, (), {
        "type": "draft.revised", "draftId": "hanoi", "replicaId": "device", "source": source,
        "base": None if parent is None else parent.to_value(),
    })
    assert store.append(revisions, parent, (revision,)).kind == "accepted"
    return _request(store, student, revision.position, assignment_id, submitted_at)


def _request(store, student, revision, assignment_id, submitted_at):
    requests = f"principal/{student}/submission/device/requests"
    head = store.head(requests)
    data = {
        "type": "submission.requested", "submissionId": f"{student}-{_iso(submitted_at)}-{head}",
        "playgroundId": "hanoi", "revision": revision.to_value(), "submittedAt": _iso(submitted_at),
        **({} if assignment_id is None else {"assignmentId": assignment_id}),
    }
    assert store.append(requests, head, (_record(requests, head, (revision,), data),)).kind == "accepted"
    return requests


class AssignmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = FileReplicaLogStore(Path(self.temporary.name) / "replica")
        self.clock = _Clock(DUE - timedelta(hours=2))
        self.service = AssignmentService(LogWriter(self.store), _directory, lambda: RELEASES, self.clock)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _publish(self, **fields):
        return self.service.publish("t1", {
            "classId": "c1", "playgroundId": "hanoi", "title": "汉诺塔第一题", "dueAt": _iso(DUE), **fields,
        })

    def _judge(self, received: datetime):
        logs = tuple(sorted({log for log in self.store.log_ids() if log.endswith("/requests")}))
        self.clock.now = received
        consumer = SubmissionRequestConsumer(LogWriter(self.store), logs, _Tags(), assignment=self.service.latest, clock=self.clock)
        consumer.run_once()
        return SubmissionReader(self.store).list()

    def test_publishing_snapshots_the_roster_and_writes_each_students_feed(self) -> None:
        published = self._publish(instructions="三个盘子")
        self.assertEqual(published.assignees, ("s1", "s2"))
        self.assertEqual(published.version_id, "v1")
        for student in ("s1", "s2"):
            [entry] = read_all(self.store, feed_log_id(student))
            self.assertEqual(entry.data["assignmentId"], published.assignment_id)
            self.assertEqual(entry.data["revision"], published.revision)
            self.assertNotIn("assignees", entry.data)
        with self.assertRaises(AssignmentNotFound):
            self.service.publish("t2", {"classId": "c1", "playgroundId": "hanoi", "title": "x"})

    def test_two_open_assignments_on_one_course_are_refused(self) -> None:
        first = self._publish(closesAt=_iso(DUE))
        with self.assertRaises(AssignmentConflict):
            self._publish()
        # 接收窗不重叠就可以：第一份关了以后再开第二份。
        self._publish(opensAt=_iso(DUE), dueAt=_iso(DUE + timedelta(days=1)))
        with self.assertRaises(AssignmentConflict):
            self.service.revise("t1", first.assignment_id, {"closesAt": None})

    def test_device_time_counts_within_the_grace_period(self) -> None:
        self.assertEqual(counted_at(_iso(DUE), DUE + timedelta(minutes=20)), DUE)
        self.assertEqual(counted_at(_iso(DUE), DUE + timedelta(hours=2)), DUE + timedelta(hours=2))
        self.assertEqual(counted_at(_iso(DUE + timedelta(hours=1)), DUE), DUE)
        self.assertEqual(counted_at(None, DUE), DUE)

    def test_a_wrong_device_clock_never_costs_a_student_who_was_in_time(self) -> None:
        published = self._publish(opensAt=_iso(DUE - timedelta(hours=1)), closesAt=_iso(DUE))
        # 时钟慢 5 分钟，开始后 2 分钟交；时钟快 4 分钟，截止前 2 分钟交。
        _submit(self.store, "s1", published.assignment_id, DUE - timedelta(minutes=63))
        self._judge(DUE - timedelta(minutes=58))
        _submit(self.store, "s2", published.assignment_id, DUE + timedelta(minutes=2))
        receipts = self._judge(DUE - timedelta(minutes=2))
        self.assertEqual([(item.status, item.late, item.code) for item in receipts], [("completed", False, None)] * 2)
        # 收到时还没开始，设备说开始了也不算。
        self.store = FileReplicaLogStore(Path(self.temporary.name) / "early")
        _submit(self.store, "s1", published.assignment_id, DUE - timedelta(minutes=59))
        self.assertEqual([item.code for item in self._judge(DUE - timedelta(minutes=61))], ["assignment.not_open"])

    def test_a_time_no_calendar_holds_fails_alone(self) -> None:
        published = self._publish()
        requests = _submit(self.store, "s1", published.assignment_id, DUE)
        [first] = read_all(self.store, requests)
        broken = {**first.data, "submissionId": "broken", "submittedAt": "0001-01-01T00:00:00+01:00"}
        self.store.append(requests, first.position, (_record(requests, first.position, first.requires, broken),))
        _submit(self.store, "s1", published.assignment_id, DUE, "print(2)\n")
        # 它后面的一份照样处理，全班的列表也照样读得出。
        self.assertEqual([item.status for item in self._judge(DUE)], ["completed", "completed"])

    def test_two_teachers_changing_different_things_at_once_keep_both(self) -> None:
        published = self._publish()
        later, others = _iso(DUE + timedelta(days=1)), []

        def directory():
            # 第一位老师的修改做到一半，第二位的修改进来了。
            if not others:
                others.append(threading.Thread(
                    target=lambda: self.service.revise("t1", published.assignment_id, {"dueAt": later}), daemon=True,
                ))
                others[0].start()
                others[0].join(0.2)
            return _directory()

        self.service._directory = directory
        self.service.revise("t1", published.assignment_id, {"ai": False})
        others[0].join(2)
        latest = self.service.latest(published.assignment_id)
        self.assertEqual((latest.ai, latest.due_at), (False, DUE + timedelta(days=1)))

    def test_feeds_left_half_written_are_completed(self) -> None:
        write = self.store.append

        def append(log_id, head, records):
            if log_id == feed_log_id("s2"):
                raise ReplicaLogFileError("disk is full")
            return write(log_id, head, records)

        self.store.append = append  # type: ignore[method-assign]
        with self.assertRaises(ReplicaLogFileError):
            self._publish()
        self.store.append = write  # type: ignore[method-assign]
        self.assertEqual([len(read_all(self.store, feed_log_id(student))) for student in ("s1", "s2")], [1, 0])
        # 重启，或老师再点一次（那份已经在收，所以拒绝），都把没收到的学生补上；收到过的不重复。
        root = Path(self.temporary.name)
        shutil.copytree(root / "replica", root / "restarted")
        restarted = FileReplicaLogStore(root / "restarted")
        AssignmentService(LogWriter(restarted), _directory, lambda: RELEASES, self.clock)
        with self.assertRaises(AssignmentConflict):
            self._publish()
        for store in (restarted, self.store):
            [one], [two] = (read_all(store, feed_log_id(student)) for student in ("s1", "s2"))
            self.assertEqual(one.data, two.data)

    def test_receipts_say_late_closed_and_not_assigned(self) -> None:
        published = self._publish(closesAt=_iso(DUE + timedelta(days=1)))
        before_due = DUE - timedelta(minutes=5)
        # s1 断网时按时交，截止后 20 分钟才连上：不算迟交。
        _submit(self.store, "s1", published.assignment_id, before_due)
        self._judge(DUE + timedelta(minutes=20))
        # s2 也是截止前交，但三小时后才到：设备时间超出宽限期，按收到的时间算迟交。
        _submit(self.store, "s2", published.assignment_id, before_due)
        receipts = {item.principal_id: item for item in self._judge(DUE + timedelta(hours=3))}
        on_time, late = receipts["s1"], receipts["s2"]
        self.assertEqual((on_time.status, on_time.late, on_time.assignment_revision), ("completed", False, published.revision))
        self.assertEqual((late.status, late.late, late.received_at), ("completed", True, "2026-12-01T11:00:00.000Z"))

        _submit(self.store, "s3", published.assignment_id, DUE)
        [rejected] = [item for item in self._judge(DUE) if item.status == "failed"]
        self.assertEqual(rejected.code, "assignment.not_assigned")

    def _worker(self):
        log = LogWriter(self.store)
        worker = SubmissionRequestConsumer(log, (), _Tags(), assignment=self.service.latest, clock=self.clock)
        log.subscribe(lambda log_id, _head: worker.follow(log_id))
        return log, worker

    def test_a_backlog_or_a_restart_does_not_make_a_received_submission_late(self) -> None:
        published = self._publish(closesAt=_iso(DUE + timedelta(minutes=1)))
        self.clock.now = DUE - timedelta(minutes=5)
        _, worker = self._worker()
        requests = _submit(self.store, "s1", published.assignment_id, DUE - timedelta(minutes=6))
        worker.follow(requests)
        [request] = read_all(self.store, requests)

        # 收到了，没来得及处理就停了；几小时后重启，客户端又把同一条请求送了一遍。
        self.clock.now = DUE + timedelta(hours=5)
        self.store = FileReplicaLogStore(Path(self.temporary.name) / "replica")
        log, _ = self._worker()
        self.assertEqual(log.append(requests, None, (request,)).kind, "current")
        [receipt] = self._judge(DUE + timedelta(hours=6))
        self.assertEqual((receipt.status, receipt.late), ("completed", False))
        self.assertEqual(receipt.received_at, "2026-12-01T07:55:00.000Z")

        # 之后真正晚到的一条按它自己到的时刻判。
        _submit(self.store, "s1", published.assignment_id, DUE, "print(2)\n")
        second = max(self._judge(DUE + timedelta(hours=7)), key=lambda item: item.received_at)
        self.assertEqual((second.status, second.late, second.received_at), ("completed", True, "2026-12-01T15:00:00.000Z"))

    def test_an_arrival_that_cannot_be_written_keeps_its_time_until_it_can(self) -> None:
        published = self._publish(closesAt=_iso(DUE + timedelta(minutes=1)))
        _, worker = self._worker()
        write, full = self.store.append, True

        def append(log_id, head, records):
            if full and log_id.endswith("/arrivals"):
                raise ReplicaLogFileError("disk is full")
            return write(log_id, head, records)

        self.store.append = append  # type: ignore[method-assign]
        self.clock.now = DUE - timedelta(minutes=5)
        requests = _submit(self.store, "s1", published.assignment_id, DUE - timedelta(minutes=6))
        with self.assertLogs("picopg.server.worker", "ERROR"):
            self.assertTrue(worker.follow(requests))
            self.assertEqual(worker.run_once(), 0)
        # 几小时后又来一条，这时磁盘好了：第一条仍按它自己到的时刻，不被后一条盖成迟交。
        full = False
        self.clock.now = DUE + timedelta(hours=5)
        _submit(self.store, "s1", published.assignment_id, DUE + timedelta(hours=5), "print(2)\n")
        worker.follow(requests)
        arrivals = [record.data["receivedAt"] for record in read_all(self.store, arrival_log(requests))]
        self.assertEqual(arrivals, ["2026-12-01T07:55:00.000Z", "2026-12-01T13:00:00.000Z"])
        first, second = self._judge(DUE + timedelta(hours=6))
        self.assertEqual((first.status, first.late, first.received_at), ("completed", False, arrivals[0]))
        self.assertEqual((second.status, second.late, second.received_at), ("completed", True, arrivals[1]))

    def test_retrying_a_failed_submission_keeps_when_it_was_first_seen(self) -> None:
        published = self._publish()
        requests = _submit(self.store, "s1", published.assignment_id, DUE - timedelta(minutes=6))

        class _Broken:
            def create(self, **_values) -> str:
                raise RuntimeError("git is unavailable")

        self.clock.now = DUE - timedelta(minutes=5)
        # 没有收到记录（例如升级前的请求）：第一次轮到它时补记，git 坏了几小时也不改。
        worker = SubmissionRequestConsumer(LogWriter(self.store), (requests,), _Broken(), assignment=self.service.latest, clock=self.clock)
        with self.assertLogs("picopg.server.worker", "ERROR"):
            self.assertEqual(worker.run_once(), 0)
        [receipt] = self._judge(DUE + timedelta(hours=6))
        self.assertEqual((receipt.late, receipt.received_at), (False, "2026-12-01T07:55:00.000Z"))

    def test_the_current_revision_judges_a_submission_already_on_its_way(self) -> None:
        published = self._publish()
        _submit(self.store, "s1", published.assignment_id, DUE + timedelta(hours=1))
        # 学生交得晚了一小时；老师在它到达之前把截止时间延后一天。
        changed = self.service.revise("t1", published.assignment_id, {"dueAt": _iso(DUE + timedelta(days=1))})
        [receipt] = self._judge(DUE + timedelta(hours=1))
        self.assertEqual((receipt.late, receipt.assignment_revision), (False, changed.revision))
        self.assertEqual(len(read_all(self.store, feed_log_id("s1"))), 2)

    def test_the_same_code_handed_in_twice_counts_once(self) -> None:
        published = self._publish()
        requests = _submit(self.store, "s1", published.assignment_id, DUE - timedelta(hours=1))
        revision = read_all(self.store, requests)[0].requires[0]
        _request(self.store, "s1", revision, published.assignment_id, DUE - timedelta(minutes=59))
        self.assertEqual(len(self._judge(DUE - timedelta(minutes=59))), 2)

        class _NoComments:
            def comments(self, principal_id, draft_id):
                return ()

        history = history_value(SubmissionReader(self.store), _NoComments(), "s1")["submissions"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["assignmentId"], published.assignment_id)
        overview = assignment_overview(published, SubmissionReader(self.store).list(), lambda _item: False)
        self.assertEqual(
            [(item["principalId"], item["status"], item["attempts"]) for item in overview["students"]],
            [("s1", "submitted", 1), ("s2", "missing", 0)],
        )


    def _hand_in(self, student: str, assignment_id: str, at: datetime, source: str):
        """提交并立刻判：返回这个学生最后收到的那一份。"""
        _submit(self.store, student, assignment_id, at, source)
        return max((item for item in self._judge(at) if item.principal_id == student), key=lambda item: item.submitted_at)

    def test_after_closing_only_students_already_handed_in_may_correct(self) -> None:
        published = self._publish(closesAt=_iso(DUE + timedelta(days=1)))
        on_time = self._hand_in("s1", published.assignment_id, DUE - timedelta(minutes=5), "print(1)\n")
        self.assertEqual((on_time.status, on_time.late), ("completed", False))
        closed = DUE + timedelta(days=2)
        corrected = self._hand_in("s1", published.assignment_id, closed, "print(2)\n")
        self.assertEqual((corrected.status, corrected.assignment_id), ("completed", published.assignment_id))
        never = self._hand_in("s2", published.assignment_id, closed, "print(1)\n")
        self.assertEqual((never.status, never.code), ("failed", "assignment.closed"))
        # 被拒的那次不算交过：再交一次还是不收。
        again = self._hand_in("s2", published.assignment_id, closed + timedelta(minutes=1), "print(3)\n")
        self.assertEqual(again.code, "assignment.closed")

    def test_handing_in_one_assignment_does_not_open_another_that_closed(self) -> None:
        first = self._publish(closesAt=_iso(DUE))
        self._hand_in("s1", first.assignment_id, DUE - timedelta(hours=1), "print(1)\n")
        second = self._publish(opensAt=_iso(DUE), dueAt=_iso(DUE + timedelta(hours=1)), closesAt=_iso(DUE + timedelta(hours=2)))
        after = DUE + timedelta(hours=5)
        self.assertEqual(self._hand_in("s1", second.assignment_id, after, "print(2)\n").code, "assignment.closed")
        self.assertEqual(self._hand_in("s1", first.assignment_id, after + timedelta(minutes=1), "print(2)\n").status, "completed")
        # 不带作业的提交也不算交过这份作业。
        self._hand_in("s2", None, DUE - timedelta(hours=1), "print(1)\n")
        self.assertEqual(self._hand_in("s2", first.assignment_id, after, "print(2)\n").code, "assignment.closed")

    def test_a_correction_from_another_device_after_a_restart_still_counts(self) -> None:
        published = self._publish(closesAt=_iso(DUE))
        self._hand_in("s1", published.assignment_id, DUE - timedelta(hours=1), "print(1)\n")
        self.store = FileReplicaLogStore(Path(self.temporary.name) / "replica")
        self.service = AssignmentService(LogWriter(self.store), _directory, lambda: RELEASES, self.clock)
        [first] = read_all(self.store, "principal/s1/submission/device/requests")
        phone = "principal/s1/submission/phone/requests"
        at = DUE + timedelta(days=1)
        self.store.append(phone, None, (_record(phone, None, first.requires, {
            **first.data, "submissionId": "from-phone", "submittedAt": _iso(at),
        }),))
        self.assertEqual({item.submission_id: item.status for item in self._judge(at)}["from-phone"], "completed")

    def test_closing_by_hand_is_the_same_as_closing_on_time(self) -> None:
        published = self._publish(closesAt=None)
        self._hand_in("s1", published.assignment_id, DUE - timedelta(hours=1), "print(1)\n")
        self.clock.now = DUE - timedelta(minutes=40)
        self.service.revise("t1", published.assignment_id, {"closesAt": _iso(self.clock.now)})
        corrected = self._hand_in("s1", published.assignment_id, DUE - timedelta(minutes=30), "print(2)\n")
        self.assertEqual((corrected.status, corrected.late), ("completed", False), "still before the due time")
        self.assertEqual(self._hand_in("s2", published.assignment_id, DUE - timedelta(minutes=30), "x=1\n").code, "assignment.closed")
        # 重开以后第一次交的又收了，过了截止算迟交。
        self.service.revise("t1", published.assignment_id, {"closesAt": _iso(DUE + timedelta(days=3))})
        late = self._hand_in("s2", published.assignment_id, DUE + timedelta(days=2), "x=2\n")
        self.assertEqual((late.status, late.late), ("completed", True))

    def test_an_assignment_remembers_the_lesson_it_came_from_only_if_the_class_had_it(self) -> None:
        taught = LessonSource("l-1", "for", "lesson-v7")
        self.service = AssignmentService(
            LogWriter(self.store), _directory, lambda: RELEASES, self.clock,
            lesson=lambda class_id, run_id: taught if (class_id, run_id) == ("c1", "l-1") else None,
        )
        published = self._publish(runId="l-1", closesAt=_iso(DUE))
        self.assertEqual((published.source, published.version_id, published.lecture_id), (taught, "v1", None))
        revised = self.service.revise("t1", published.assignment_id, {"title": "改名"})
        self.assertEqual(revised.source, taught)
        source = {"runId": "l-1", "lessonId": "for", "versionId": "lesson-v7"}
        self.assertEqual(dict(read_all(self.store, feed_log_id("s1"))[-1].data["source"]), source)
        restarted = AssignmentService(LogWriter(self.store), _directory, lambda: RELEASES, self.clock)
        self.assertEqual(restarted.latest(published.assignment_id).source, taught)
        with self.assertRaises(AssignmentNotFound):
            self._publish(runId="l-other", opensAt=_iso(DUE), dueAt=None)
        # 来源由服务器自己核对出来，不收客户端写好的；没有来源的旧作业照旧。
        with self.assertRaises(AssignmentError):
            self._publish(source=source, opensAt=_iso(DUE), dueAt=None)
        with self.assertRaises(AssignmentError):
            self.service.revise("t1", published.assignment_id, {"runId": "l-1"})
        plain = self._publish(opensAt=_iso(DUE), dueAt=None)
        self.assertIsNone(plain.source)
        self.assertNotIn("source", read_all(self.store, feed_log_id("s1"))[-1].data)

    def test_a_course_with_nowhere_to_keep_submissions_is_not_assigned(self) -> None:
        self.service = AssignmentService(
            LogWriter(self.store), _directory, lambda: RELEASES, self.clock, submittable=lambda playground: playground == "maze",
        )
        with self.assertRaises(AssignmentNotSubmittable):
            self._publish()
        self.assertEqual(read_all(self.store, feed_log_id("s1")), ())


class AssignmentHttpTest(unittest.TestCase):
    def test_teacher_routes_and_the_students_feed_grant(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = FileReplicaLogStore(root / "replica")
            sessions = tuple(
                PrincipalSession.create(principal, "device", f"{principal}-token", {}, ["submissions"])
                for principal in ("t1", "t2", "s1", "s2")
            )
            server = PicoPGHttpServer(("127.0.0.1", 0), store, "operator-token", root / "packages", principal_sessions=sessions)
            server.mount(replace(server.services, assignments=AssignmentService(
                server.log, server.services.class_rosters.directory, lambda: RELEASES,
            )))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host, port = server.server_address
            base = f"http://{host}:{port}"
            try:
                self.assertEqual(_call(base, "/api/v1/operator/classes/c1", "operator-token", "POST",
                                       {"teachers": ["t1"], "students": ["s1", "s2"]})[0], 201)
                status, made = _call(base, "/api/v1/teacher/assignments", "t1-token", "POST",
                                     {"classId": "c1", "playgroundId": "hanoi", "title": "第一题"})
                self.assertEqual(status, 201, made)
                assignment_id = made["assignment"]["assignmentId"]
                self.assertEqual(_call(base, "/api/v1/teacher/assignments", "t1-token", "POST",
                                       {"classId": "c1", "playgroundId": "hanoi", "title": "第二题"})[0], 409)
                self.assertEqual(_call(base, "/api/v1/teacher/assignments", "t2-token", "POST",
                                       {"classId": "c1", "playgroundId": "hanoi", "title": "x"})[0], 404)
                self.assertEqual(_call(base, "/api/v1/teacher/assignments", "t1-token", "POST",
                                       {"classId": "c1", "playgroundId": "hanoi", "title": "x", "color": "red"})[0], 400)
                status, closed = _call(base, f"/api/v1/teacher/assignments/{assignment_id}", "t1-token", "POST",
                                       {"closesAt": made["assignment"]["opensAt"]})
                self.assertEqual(status, 200, closed)
                self.assertNotEqual(closed["assignment"]["revision"], made["assignment"]["revision"])
                status, listed = _call(base, "/api/v1/teacher/assignments", "t1-token")
                self.assertEqual(status, 200)
                [overview] = listed["assignments"]
                self.assertEqual([item["status"] for item in overview["students"]], ["missing", "missing"])
                self.assertEqual(_call(base, "/api/v1/teacher/assignments", "t2-token")[1], {"assignments": []})
                self.assertEqual(_call(base, "/api/v1/teacher/courses", "t1-token"), (200, {"courses": []}))
                self.assertEqual(_call(base, "/api/v1/teacher/courses", "t2-token")[1]["error"]["code"], "teacher.forbidden")
                self.assertEqual(_call(base, "/api/v1/teacher/courses", "nobody")[1]["error"]["code"], "auth.required")

                reads = 0
                real_read = store.read

                def counted(log_id, after, limit):
                    nonlocal reads
                    page = real_read(log_id, after, limit)
                    if log_id.endswith("/assignments") and page.records:
                        reads += len(page.records)
                    return page

                store.read = counted  # type: ignore[method-assign]
                self.assertIsNone(server.services.assignments.without_ai("s1", "hanoi"))
                self.assertIsNone(server.services.assignments.without_ai("s1", "hanoi"))
                self.assertEqual(reads, 0, "checking AI policy reuses the caught-up assignment projection")

                authorization = server.log_authorization
                self.assertEqual(authorization.access(AuthenticatedReplica("s1", "device"), feed_log_id("s1")), "read")
                self.assertIsNone(authorization.access(AuthenticatedReplica("s1", "device"), feed_log_id("s2")))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


def _lesson(title: str) -> dict:
    return {"id": "for-lesson", "title": title, "slides": [{"id": "p1"}]}


class School:
    """两个班的真服务器：shared 同时在 c1 和 c2；提交由真的 worker 处理。"""

    PEOPLE = ("t1", "t2", "s1", "s2", "shared")

    def __init__(self, case: unittest.TestCase) -> None:
        temporary = tempfile.TemporaryDirectory()
        case.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.start()
        case.addCleanup(self.stop)
        self.roster("c1", "t1", "s1", "s2", "shared")
        self.roster("c2", "t2", "shared")
        for playground in ("hanoi", "maze", "nowhere"):
            self.server.services.playgrounds.publish(playground, None, "application/zip", _package(playground))

    def start(self) -> None:
        self.server = build_server(
            self.root, port=0, token="op", submission_tag_writer=_Tags(),
            principal_sessions=[PrincipalSession.create(name, "device", name, {}, ["submissions", "drafts"]) for name in self.PEOPLE],
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://%s:%s" % self.server.server_address

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def roster(self, class_id: str, teacher: str, *students: str) -> None:
        self.server.services.class_rosters.replace(class_id, [teacher], list(students))

    def ask(self, who: str, path: str, body: object | None = None):
        return _call(self.base, f"/api/v1/{path}", who, "GET" if body is None else "POST", body)

    def assign(self, **fields):
        return self.ask("t1", "teacher/assignments", {"classId": "c1", "playgroundId": "hanoi", "title": "第一题", **fields})


class AssignmentSourceHttpTest(unittest.TestCase):
    def test_a_lesson_becomes_the_source_only_for_the_class_that_had_it(self) -> None:
        school = School(self)
        runs = {}
        for teacher, class_id in (("t1", "c1"), ("t2", "c2")):
            status, made = school.ask(teacher, "teacher/lessons", {"classId": class_id, "design": _lesson(class_id)})
            self.assertEqual(status, 201, made)
            runs[class_id] = made["lesson"]
        # 下了课才布置也行；老师挑得到的只有自己班上过的。
        self.assertEqual(school.ask("t1", f"teacher/lessons/{runs['c1']['runId']}/end", {})[0], 200)
        taught = school.ask("t1", "teacher/lessons/taught")[1]["lessons"]
        self.assertEqual([item["runId"] for item in taught], [runs["c1"]["runId"]])

        for run_id in (runs["c2"]["runId"], "l-made-up"):
            status, refused = school.assign(runId=run_id)
            self.assertEqual((status, refused["error"]["code"]), (404, "assignment.not_found"))
        self.assertEqual(school.assign(source={"runId": runs["c1"]["runId"]})[0], 400)
        status, made = school.assign(runId=runs["c1"]["runId"])
        self.assertEqual(status, 201, made)
        lesson = runs["c1"]["lesson"]
        self.assertEqual(made["assignment"]["source"], {
            "runId": runs["c1"]["runId"], "lessonId": "for-lesson", "versionId": lesson["versionId"],
        })
        current = {item.playground_id: item.version_id for item in school.server.services.playgrounds.catalog()}
        self.assertEqual(made["assignment"]["versionId"], current["hanoi"])
        self.assertNotEqual(made["assignment"]["versionId"], lesson["versionId"])
        self.assertNotIn("lectureId", made["assignment"])

    def test_a_course_without_a_repository_is_marked_and_refused(self) -> None:
        school = School(self)
        courses = {item["playgroundId"]: item["assignable"] for item in school.ask("t1", "teacher/courses")[1]["courses"]}
        self.assertEqual(courses, {"hanoi": True, "maze": True, "nowhere": False})
        status, refused = school.assign(playgroundId="nowhere")
        self.assertEqual((status, refused["error"]["code"]), (400, "assignment.not_submittable"))


def _call(base: str, path: str, token: str, method: str = "GET", value: object | None = None):
    body = None if value is None else json.dumps(value).encode()
    request = urllib.request.Request(base + path, method=method, data=body, headers={
        "Authorization": f"Bearer {token}", **({"Content-Type": "application/json"} if body else {}),
    })
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.loads(error.read())



class AiSwitchTest(unittest.TestCase):
    def test_an_assignment_without_ai_turns_the_course_ai_and_the_tutor_off_while_it_is_open(self) -> None:
        import http.client

        from picopg.server.domains.ai.access import AiAccess
        from picopg.server.domains.ai.agent import CourseAgentService
        from picopg.server.domains.ai.model import DshModel
        from tests.skills import SkillTable
        from tests.test_ai_model import FakeDsh, said, step

        dsh = FakeDsh()
        self.addCleanup(dsh.close)
        dsh.lines = [step(1), said(1)]

        def post(token, course):
            prompt = "pico.tutor" if course is None else "course.agent"
            connection = http.client.HTTPConnection(*server.server_address)
            connection.request(
                "POST", "/api/v1/ai/turn",
                json.dumps({"prompt": prompt, "course": course, "input": {"messages": [{"role": "user", "content": "在吗"}], "tools": [], "steps": 12}}).encode(),
                {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            response = connection.getresponse()
            status, text = response.status, response.read().decode()
            connection.close()
            return status, text

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sessions = [PrincipalSession.create(name, "device", f"{name}-token", {}, ["playgrounds"]) for name in ("t1", "s1")]
            server = PicoPGHttpServer(
                ("127.0.0.1", 0), FileReplicaLogStore(root / "replica"), "op", root / "packages",
                principal_sessions=sessions, ai_services=AiServices(course_agent=CourseAgentService(DshModel(dsh.url), SkillTable({}))), ai_access=AiAccess(["s1"]),
            )
            server.services.class_rosters.replace("c1", ["t1"], ["s1"])
            server.mount(replace(server.services, assignments=AssignmentService(
                server.log, server.services.class_rosters.directory, lambda: RELEASES,
            )))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            course = {"playgroundId": "hanoi", "versionId": "v1"}
            other = {**course, "playgroundId": "maze"}
            try:
                quiz = server.services.assignments.publish("t1", {"classId": "c1", "playgroundId": "hanoi", "title": "小测", "ai": False})
                self.assertFalse(quiz.ai)
                status, text = post("s1-token", course)
                error = json.loads(text)["error"]
                self.assertEqual((status, error["code"]), (403, "ai.closed_by_assignment"))
                self.assertIn("小测", error["message"])
                self.assertEqual(post("s1-token", other)[0], 200, "other courses keep their AI")
                self.assertEqual(post("s1-token", None)[0], 403, "nor can the tutor answer during the quiz")

                server.services.assignments.revise("t1", quiz.assignment_id, {"ai": True})
                self.assertEqual(post("s1-token", course)[0], 200, "turning AI back on")
                server.services.assignments.revise("t1", quiz.assignment_id, {"ai": False, "closesAt": _iso(datetime.now(timezone.utc))})
                self.assertEqual(post("s1-token", course)[0], 200, "a closed assignment no longer holds AI back")
                with self.assertRaises(AssignmentError):
                    server.services.assignments.revise("t1", quiz.assignment_id, {"ai": "no"})
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
