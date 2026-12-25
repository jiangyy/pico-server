"""A teacher's unpublished review of one Submission: private, editable, continued on any device.

Drafts live in Logs no client replicates, so only the teacher's HTTP routes read them.
Publishing turns the draft into comments and clears it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from picopg.server.domains.review.comments import CommentError, review_fields
from picopg.server.platform.ids import encode_component
from picopg.server.platform.persistence.writer import LogWriter
from picopg.server.platform.persistence.reads import read_all
from picopg.server.platform.validation import require_non_blank_text, utc_now

DRAFTED = "review.drafted"
CLEARED = "review.cleared"
#: 一轮批改最多这么多条：再多学生也看不过来。
MAX_ITEMS = 50
MAX_TEXT = 2_000


@dataclass(frozen=True, slots=True)
class ReviewDraft:
    #: 存下它的那条记录；发布时用它认出“这一份已经公开过了”。
    id: str
    items: tuple[Mapping[str, object], ...]
    saved_at: str

    def value(self) -> dict[str, object]:
        return {"comments": [dict(item) for item in self.items], "savedAt": self.saved_at}


def draft_log_id(teacher: str, request_record_id: str) -> str:
    return (
        f"teacher/{encode_component(teacher, 'teacher')}"
        f"/review/{encode_component(request_record_id, 'requestRecordId')}"
    )


def checked_items(value: object) -> tuple[dict[str, object], ...]:
    """草稿里的每一条照评语的规则校验：发布时不会因为一条坏的整轮失败。"""
    if not isinstance(value, (list, tuple)) or len(value) > MAX_ITEMS:
        raise CommentError(f"comments must be an array of at most {MAX_ITEMS}")
    items: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise CommentError("each comment must be an object")
        text = require_non_blank_text(item.get("text"), "text", error_type=CommentError)
        if len(text) > MAX_TEXT:
            raise CommentError("comment text is too long")
        extra = review_fields({key: entry for key, entry in item.items() if key != "text"})
        items.append({"text": text, **extra})
    return tuple(items)


class ReviewDrafts:
    def __init__(self, log: LogWriter, clock: Callable[[], str] = utc_now) -> None:
        self._log = log
        self._store = log.store
        self._clock = clock
        self._lock = threading.Lock()

    def get(self, teacher: str, request_record_id: str) -> ReviewDraft | None:
        records = read_all(self._store, draft_log_id(teacher, request_record_id))
        if (
            not records
            or not isinstance(records[-1].data, Mapping)
            or records[-1].data.get("type") != DRAFTED
        ):
            return None
        data = records[-1].data
        return ReviewDraft(records[-1].id, checked_items(data.get("comments")), str(data.get("savedAt")))

    def save(self, teacher: str, request_record_id: str, comments: object) -> ReviewDraft:
        items, saved_at = checked_items(comments), self._clock()
        with self._lock:
            record = self._log.add(
                draft_log_id(teacher, request_record_id),
                {"type": DRAFTED, "comments": items, "savedAt": saved_at},
            )
        return ReviewDraft(record.id, items, saved_at)

    def clear(self, teacher: str, request_record_id: str, published: ReviewDraft) -> None:
        """只清掉刚公开的那一份：公开的同时又存下的新草稿留着。"""
        log_id = draft_log_id(teacher, request_record_id)
        with self._lock:
            head = self._store.head(log_id)
            if head is not None and head.record_id == published.id:
                self._log.add(log_id, {"type": CLEARED, "clearedAt": self._clock()})
