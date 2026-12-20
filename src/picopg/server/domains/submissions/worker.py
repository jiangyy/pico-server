from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from threading import Lock
from typing import Protocol

from picopg.server.platform.persistence.reads import read_after, read_all
from picopg.server.domains.assignments.model import AssignmentRevision
from picopg.server.domains.assignments.protocol import time_value
from picopg.server.platform.workers import Retry
from picopg.server.domains.submissions.logs import is_request_log, result_log
from picopg.server.domains.submissions.protocol import decode_request, read_source
from picopg.server.domains.submissions.receipt import judge
from picopg.server.platform.validation import require_non_blank_text
from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord, record_id_of


class SubmissionTagWriter(Protocol):
    def create(
        self,
        *,
        idempotency_key: str,
        submission_id: str,
        playground_id: str,
        revision: Position,
        source: str,
    ) -> str: ...


class SubmissionRequestConsumer:
    def __init__(
        self,
        store: ReplicaLogStore,
        request_logs: tuple[str, ...],
        tags: SubmissionTagWriter,
        on_result: Callable[[str, Position], None] | None = None,
        assignment: Callable[[str], AssignmentRevision | None] = lambda _id: None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if len(set(request_logs)) != len(request_logs):
            raise ValueError("request_logs must be unique")
        if any(not is_request_log(log_id) for log_id in request_logs):
            raise ValueError("request_logs must contain only Submission Request Logs")
        self._store = store
        self._request_logs = set(request_logs)
        self._lock = Lock()
        self._tags = tags
        self._on_result = on_result or (lambda _log_id, _head: None)
        self._assignment = assignment
        self._clock = clock
        # 每个请求日志：处理到哪一条请求、结果日志的头（只有这里写它）。第一次看到时从结果日志里重建。
        self._cursors: dict[str, Position | None] = {}
        self._heads: dict[str, Position | None] = {}
        self._retry = Retry()

    def run_once(self) -> int:
        """一个学生的日志出错不挡住其他学生。坏请求记成失败；基础设施错误（git、磁盘、超时）只让这个日志退避重试，
        游标不前移，修好以后从卡住的那条接着做。"""
        with self._lock:
            request_logs = tuple(sorted(self._request_logs))
        handled = 0
        for log_id in request_logs:
            if not self._retry.ready(log_id):
                continue
            try:
                handled += self._run_log(log_id)
            except Exception as error:
                self._retry.failed(log_id, error)
            else:
                self._retry.succeeded(log_id)
        return handled

    def next_wake_delay(self) -> float | None:
        return self._retry.next_delay()

    def add_request_log(self, log_id: str) -> None:
        if not is_request_log(log_id):
            raise ValueError("log_id is not a Submission Request Log")
        with self._lock:
            self._request_logs.add(log_id)

    def _run_log(self, request_log: str) -> int:
        output_log = result_log(request_log)
        if request_log not in self._cursors:
            self._cursors[request_log], self._heads[request_log] = self._resume(request_log, output_log)
        handled = 0
        for request in read_after(self._store, request_log, self._cursors[request_log]):
            head = self._heads[request_log]
            data, requires = self._result(request)
            dependencies = _unique((request.position, *requires), output_log)
            record = _record(output_log, head, dependencies, data)
            appended = self._store.append(output_log, head, (record,))
            if appended.kind != "accepted":
                raise RuntimeError(f"{output_log} lost its single writer")
            self._heads[request_log] = record.position
            self._cursors[request_log] = request.position
            self._on_result(output_log, record.position)
            handled += 1
        return handled

    def _resume(self, request_log: str, output_log: str) -> tuple[Position | None, Position | None]:
        """已经有结果的请求之后接着做：结果按请求的顺序写，所以最后一个结果对应的请求就是游标。"""
        results = read_all(self._store, output_log)
        completed = {
            position
            for record in results
            for position in record.requires[:1]
            if position.log_id == request_log
        }
        cursor = None
        for request in read_all(self._store, request_log):
            if request.position not in completed:
                break
            cursor = request.position
        return cursor, None if not results else results[-1].position

    def _result(self, request: ReplicatedRecord) -> tuple[Mapping[str, object], tuple[Position, ...]]:
        try:
            return self._complete(request)
        except ValueError as error:
            code = getattr(error, "code", None)
            return ({
                "type": "submission.failed",
                "request": request.position.to_value(),
                "message": str(error) or "Submission is invalid",
                **({} if code is None else {"code": code}),
            }, ())

    def _complete(self, request: ReplicatedRecord) -> tuple[Mapping[str, object], tuple[Position, ...]]:
        submission = decode_request(request)
        # 收到的时刻按 worker 处理它的时间算：平时只差几毫秒，积压时会偏晚，宽限期兜住这一段。
        received = self._clock()
        receipt: dict[str, object] = {"receivedAt": time_value(received)}
        if submission.assignment_id is not None:
            receipt.update(judge(submission, self._assignment(submission.assignment_id), received))
        source = read_source(self._store, submission)
        tag = self._tags.create(
            idempotency_key=f"{request.log_id}:{request.id}",
            submission_id=submission.submission_id,
            playground_id=submission.playground_id,
            revision=submission.revision,
            source=source,
        )
        tag = require_non_blank_text(tag, "tag")
        return ({
            "type": "submission.completed",
            "submissionId": submission.submission_id,
            "playgroundId": submission.playground_id,
            "request": request.position.to_value(),
            "revision": submission.revision.to_value(),
            "tag": tag,
            **receipt,
        }, (submission.revision,))


def _unique(positions: tuple[Position, ...], own_log: str) -> tuple[Position, ...]:
    unique: list[Position] = []
    seen: set[tuple[str, str]] = set()
    for position in positions:
        if position.log_id == own_log:
            raise ValueError("result cannot require its own Log")
        key = position.log_id, position.record_id
        if key not in seen:
            unique.append(position)
            seen.add(key)
    return tuple(unique)


def _record(
    log_id: str,
    parent: Position | None,
    requires: tuple[Position, ...],
    data: Mapping[str, object],
) -> ReplicatedRecord:
    return ReplicatedRecord(record_id_of(log_id, parent, requires, data), log_id, parent, requires, data)
