"""Immutable Submission facts projected from Request and Result Logs."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from picopg.server.platform.persistence.reads import PaginationStalled, read_all
from picopg.server.domains.submissions.logs import is_request_log, request_scope, result_log
from picopg.server.domains.submissions.protocol import SubmissionError, SubmissionRequest, decode_request
from picopg.server.platform.validation import client_instant, require_non_blank_position, require_non_blank_text
from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord


logger = logging.getLogger("picopg.server")


class SubmissionNotFound(SubmissionError):
    pass


@dataclass(frozen=True, slots=True)
class Submission(SubmissionRequest):
    status: str
    tag: str | None = None
    message: str | None = None
    # 回执：服务器收到的时间，按哪份作业 Revision 收、是否迟交；被拒时的原因码。
    received_at: str | None = field(default=None, kw_only=True)
    assignment_revision: str | None = field(default=None, kw_only=True)
    late: bool = field(default=False, kw_only=True)
    code: str | None = field(default=None, kw_only=True)

class SubmissionReader:
    def __init__(self, store: ReplicaLogStore) -> None:
        self._store = store

    def list(self) -> tuple[Submission, ...]:
        return self._list(
            tuple(
                log_id
                for log_id in sorted(self._store.log_ids())
                if is_request_log(log_id)
            )
        )

    def list_for(self, principal_id: str) -> tuple[Submission, ...]:
        return self.list_for_principals((principal_id,))

    def list_for_principals(
        self, principal_ids: Iterable[str]
    ) -> tuple[Submission, ...]:
        owners = frozenset(principal_ids)
        if not owners:
            return ()
        try:
            request_logs = tuple(
                log_id
                for log_id in sorted(self._store.log_ids())
                if is_request_log(log_id)
                and request_scope(log_id)[0] in owners
            )
        except ValueError as error:
            raise SubmissionError(str(error)) from error
        return self._list(request_logs)

    def _list(self, request_logs: tuple[str, ...]) -> tuple[Submission, ...]:
        """按提交时间排；没有时间的旧请求排在前面，彼此保持日志顺序。

        请求是客户端写的：解不开的一条（worker 已经给它记了失败）跳过，不让它挡住同一学生、同一个班的其他提交。
        结果是 Server 自己写的：对不上就是完整性错误，照旧报错。
        """
        submissions: list[Submission] = []
        record_ids: set[str] = set()
        for log_id in request_logs:
            results = self._results(log_id)
            for request in self._records(log_id):
                if request.id in record_ids:
                    raise SubmissionError("submission request Record ID is not unique")
                record_ids.add(request.id)
                try:
                    decoded = decode_request(request)
                except SubmissionError as error:
                    logger.warning("skipping malformed Submission request %s:%s: %s", log_id, request.id, error)
                    continue
                submissions.append(self._submission(decoded, results.get(request.position)))
        return tuple(sorted(submissions, key=lambda item: client_instant(item.submitted_at) or ""))

    def get(self, request_record_id: str) -> Submission:
        return self._get(request_record_id, self.list())

    def get_for(
        self, request_record_id: str, principal_ids: Iterable[str]
    ) -> Submission:
        return self._get(request_record_id, self.list_for_principals(principal_ids))

    def _get(
        self, request_record_id: str, submissions: tuple[Submission, ...]
    ) -> Submission:
        matches = [
            item for item in submissions if item.request.record_id == request_record_id
        ]
        if not matches:
            raise SubmissionNotFound("submission not found")
        if len(matches) != 1:
            raise SubmissionError("submission request Record ID is ambiguous")
        return matches[0]

    def _results(self, request_log: str) -> dict[Position, ReplicatedRecord]:
        results: dict[Position, ReplicatedRecord] = {}
        for record in self._records(result_log(request_log)):
            request = _result_request(record)
            if request.log_id != request_log:
                raise SubmissionError("Submission result belongs to another Request Log")
            if request in results:
                raise SubmissionError("Submission has more than one result")
            results[request] = record
        return results

    def _records(self, log_id: str) -> tuple[ReplicatedRecord, ...]:
        try:
            return read_all(self._store, log_id)
        except PaginationStalled as error:
            raise SubmissionError(str(error)) from error

    def _submission(
        self, decoded: SubmissionRequest, result: ReplicatedRecord | None
    ) -> Submission:
        principal_id, replica_id = decoded.principal_id, decoded.replica_id
        submission_id, playground_id = decoded.submission_id, decoded.playground_id
        revision = decoded.revision
        request = {"submitted_at": decoded.submitted_at, "assignment_id": decoded.assignment_id}
        if result is None:
            return Submission(
                decoded.request, principal_id, replica_id, submission_id,
                playground_id, revision, "requested", **request,
            )
        result_data = result.data
        if not isinstance(result_data, Mapping):
            raise SubmissionError("Submission result must be an object")
        kind = result_data.get("type")
        if kind == "submission.failed":
            return Submission(
                decoded.request, principal_id, replica_id, submission_id,
                playground_id, revision, "failed", **request,
                message=require_non_blank_text(
                    result_data.get("message"),
                    "message",
                    error_type=SubmissionError,
                ),
                code=_optional_text(result_data.get("code"), "code"),
            )
        if kind != "submission.completed":
            raise SubmissionError("Submission result type is invalid")
        if result_data.get("submissionId") != submission_id:
            raise SubmissionError("Submission result names another Submission")
        if result_data.get("playgroundId") != playground_id:
            raise SubmissionError("Submission result names another Playground")
        if require_non_blank_position(
            result_data.get("revision"),
            "revision",
            error_type=SubmissionError,
        ) != revision:
            raise SubmissionError("Submission result names another Revision")
        return Submission(
            decoded.request, principal_id, replica_id, submission_id,
            playground_id, revision, "completed", **request,
            tag=require_non_blank_text(
                result_data.get("tag"),
                "tag",
                error_type=SubmissionError,
            ),
            **_receipt(result_data, decoded.assignment_id),
        )


def _receipt(data: Mapping[str, object], assignment_id: str | None) -> dict[str, object]:
    receipt: dict[str, object] = {"received_at": _optional_text(data.get("receivedAt"), "receivedAt")}
    if assignment_id is None:
        return receipt
    assignment = data.get("assignment")
    if not isinstance(assignment, Mapping) or assignment.get("id") != assignment_id:
        raise SubmissionError("Submission result names another Assignment")
    late = data.get("late")
    if not isinstance(late, bool):
        raise SubmissionError("Submission result must say whether it is late")
    receipt["assignment_revision"] = require_non_blank_text(
        assignment.get("revision"), "assignment.revision", error_type=SubmissionError
    )
    receipt["late"] = late
    return receipt


def _optional_text(value: object, name: str) -> str | None:
    return None if value is None else require_non_blank_text(value, name, error_type=SubmissionError)


def distinct(submissions: Iterable[Submission]) -> tuple[Submission, ...]:
    """同一份作业交了同一版代码（连点两次、两台设备各交一次）只算一份：留最早的那次。"""
    seen: set[tuple[str, str, Position]] = set()
    kept: list[Submission] = []
    for item in submissions:
        if item.status == "completed" and item.assignment_id is not None:
            key = (item.principal_id, item.assignment_id, item.revision)
            if key in seen:
                continue
            seen.add(key)
        kept.append(item)
    return tuple(kept)


def _result_request(record: ReplicatedRecord) -> Position:
    data = record.data
    if not isinstance(data, Mapping):
        raise SubmissionError("Submission result must be an object")
    request = require_non_blank_position(
        data.get("request"),
        "request",
        error_type=SubmissionError,
    )
    if not record.requires or record.requires[0] != request:
        raise SubmissionError("Submission result does not require its Request")
    return request
