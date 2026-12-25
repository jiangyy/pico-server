"""What a class is asked to hand in: immutable Revisions, one per publish or change."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class AssignmentRevision:
    assignment_id: str
    #: 这份 Revision 在班级作业 Log 里的 Record ID。
    revision: str
    class_id: str
    teacher: str
    #: 发布时的名单快照：学生后来转班不改历史作业。
    assignees: tuple[str, ...]
    playground_id: str
    version_id: str
    lecture_id: str | None
    title: str
    instructions: str
    opens_at: datetime
    #: 晚于它算迟交；None 不设截止。
    due_at: datetime | None
    #: 从它起不再接收；None 一直接收。
    closes_at: datetime | None
    published_at: str
    #: 做这份作业时能不能用 AI；关掉时服务端拒绝这门课的 AI 请求（例如测验）。
    ai: bool = True

    def accepts(self, at: datetime) -> bool:
        return self.opens_at <= at and not self.closed(at)

    def closed(self, at: datetime) -> bool:
        return self.closes_at is not None and at >= self.closes_at

    def late(self, at: datetime) -> bool:
        return self.due_at is not None and at > self.due_at

    def overlaps(self, other: AssignmentRevision) -> bool:
        """两份作业的接收窗有交集：同一学生同一门课只能有一份在收。"""
        return (self.closes_at is None or other.opens_at < self.closes_at) and (
            other.closes_at is None or self.opens_at < other.closes_at
        )
