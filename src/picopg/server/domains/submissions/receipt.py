"""Judging a Submission against its Assignment: which time counts, whether it is open, whether it is late."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from picopg.server.domains.assignments.model import AssignmentRevision
from picopg.server.domains.assignments.protocol import AssignmentError, parse_time
from picopg.server.domains.submissions.protocol import SubmissionError, SubmissionRequest

#: 设备时间不早于服务器收到时间这么久，就信设备：机房断网时本地交的作业不算迟交。
GRACE = timedelta(minutes=30)


class SubmissionRejected(SubmissionError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def counted_at(submitted_at: str | None, received: datetime) -> datetime:
    """按哪个时刻判迟交与停收：设备时间在宽限期内就用它；不会晚于服务器收到的时间，时钟快的设备不吃亏。"""
    if submitted_at is None:
        return received
    try:
        device = parse_time(submitted_at, "submittedAt")
    except AssignmentError:
        return received
    return device if received - GRACE <= device <= received else received


def judge(
    request: SubmissionRequest,
    revision: AssignmentRevision | None,
    received: datetime,
    handed_in: Callable[[], bool],
) -> dict[str, object]:
    """按服务器上当前的 Revision 判：改了截止时间，新规则对已经在路上的提交同样生效。

    handed_in 是这个学生在这份作业里有没有被收下过：收下过的，停收以后交的是订正。"""
    if revision is None:
        raise SubmissionRejected("assignment.unknown", "这份作业不存在")
    if request.principal_id not in revision.assignees:
        raise SubmissionRejected("assignment.not_assigned", "这份作业没有布置给你")
    if revision.playground_id != request.playground_id:
        raise SubmissionRejected("assignment.other_course", "这份作业不是这门课的")
    # 开没开始只看收到的时刻：时钟慢的设备不吃亏。
    if received < revision.opens_at:
        raise SubmissionRejected("assignment.not_open", "作业还没开始收")
    at = counted_at(request.submitted_at, received)
    if revision.closed(at) and not handed_in():
        raise SubmissionRejected("assignment.closed", "作业已经停止收了")
    return {
        "assignment": {"id": revision.assignment_id, "revision": revision.revision},
        "late": revision.late(at),
    }
