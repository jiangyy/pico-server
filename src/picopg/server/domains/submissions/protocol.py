"""Submission identity and the ownership of its pinned Revision."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from picopg.server.domains.assignments.protocol import parse_time
from picopg.server.domains.drafts.protocol import decode_revision
from picopg.server.platform.persistence.packages import validate_playground_id
from picopg.server.platform.persistence.reads import find_record
from picopg.server.domains.submissions.logs import request_scope
from picopg.server.platform.validation import require_non_blank_position, require_non_blank_text
from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord


class SubmissionError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class SubmissionRequest:
    request: Position
    principal_id: str
    replica_id: str
    submission_id: str
    playground_id: str
    revision: Position
    # 学生的设备发起提交的时间，随请求不可变；这个字段加入之前的旧请求没有。
    submitted_at: str | None = field(default=None, kw_only=True)
    # 交的是哪份作业；不带作业的课程提交没有。
    assignment_id: str | None = field(default=None, kw_only=True)


def decode_request(record: ReplicatedRecord) -> SubmissionRequest:
    try:
        principal_id, replica_id = request_scope(record.log_id)
    except ValueError as error:
        raise SubmissionError("Submission request Log is invalid") from error
    data = record.data
    if not isinstance(data, Mapping) or data.get("type") != "submission.requested":
        raise SubmissionError("request is not a Submission")
    submission_id = require_non_blank_text(
        data.get("submissionId"), "submissionId", error_type=SubmissionError
    )
    submitted_at = data.get("submittedAt")
    try:
        playground_id = validate_playground_id(data.get("playgroundId"))
        if submitted_at is not None:
            parse_time(submitted_at, "submittedAt")
    except ValueError as error:
        raise SubmissionError(str(error)) from error
    revision = require_non_blank_position(
        data.get("revision"), "revision", error_type=SubmissionError
    )
    if revision not in record.requires:
        raise SubmissionError("Submission does not require its Revision")
    assignment = data.get("assignmentId")
    return SubmissionRequest(
        record.position, principal_id, replica_id, submission_id, playground_id, revision,
        submitted_at=submitted_at,
        assignment_id=None if assignment is None else require_non_blank_text(
            assignment, "assignmentId", error_type=SubmissionError
        ),
    )


def source_from_revision(request: SubmissionRequest, record: ReplicatedRecord) -> str:
    if record.position != request.revision:
        raise SubmissionError("Submission does not reference this Revision")
    try:
        revision = decode_revision(record)
    except ValueError as error:
        raise SubmissionError("Submission Revision is invalid") from error
    if revision["principalId"] != request.principal_id:
        raise SubmissionError("Submission Revision belongs to another Principal")
    if revision["draftId"] != request.playground_id:
        raise SubmissionError("Submission Revision belongs to another Draft")
    return revision["source"]


def read_source(store: ReplicaLogStore, request: SubmissionRequest) -> str:
    record = find_record(store, request.revision)
    if record is None:
        raise SubmissionError("Submission Revision is missing")
    return source_from_revision(request, record)
