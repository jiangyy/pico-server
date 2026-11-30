"""Teacher read models assembled from several domains; pure projections, nothing stored."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from picopg.server.assignments.model import AssignmentRevision
from picopg.server.assignments.protocol import teacher_value
from picopg.server.submissions.reader import Submission, distinct


def assignment_overview(
    revision: AssignmentRevision,
    submissions: Iterable[Submission],
    reviewed: Callable[[Submission], bool],
) -> dict[str, object]:
    """每个被布置的学生：交了没有、最后一次交的是哪份、迟没迟、批了没有。"""
    mine = [item for item in distinct(submissions) if item.assignment_id == revision.assignment_id]
    students = []
    for student in revision.assignees:
        own = [item for item in mine if item.principal_id == student]
        accepted = [item for item in own if item.status == "completed"]
        last = accepted[-1] if accepted else None
        entry: dict[str, object] = {
            "principalId": student,
            "status": _status(own, last),
            "attempts": len(accepted),
        }
        if last is not None:
            entry["requestRecordId"] = last.request.record_id
            entry["late"] = last.late
            entry["reviewed"] = reviewed(last)
            if last.submitted_at is not None:
                entry["submittedAt"] = last.submitted_at
            if last.received_at is not None:
                entry["receivedAt"] = last.received_at
        elif own and own[-1].status == "failed":
            entry["message"] = own[-1].message
        students.append(entry)
    return {**teacher_value(revision), "students": students}


def _status(own: list[Submission], last: Submission | None) -> str:
    if last is not None:
        return "late" if last.late else "submitted"
    if any(item.status == "requested" for item in own):
        return "pending"
    return "rejected" if own else "missing"
