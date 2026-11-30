"""A teacher's unpublished review of one Submission: private, editable, continued on any device.

Drafts live in Logs no client replicates, so only the teacher's HTTP routes read them.
Publishing turns the draft into comments and clears it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

from picopg.server.common.ids import encode_component
from picopg.server.common.reads import read_all
from picopg.server.common.validation import require_non_blank_text, utc_now
from picopg.server.review.comments import CommentError, review_fields
from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord, record_id_of

DRAFTED = "review.drafted"
CLEARED = "review.cleared"
#: 一轮批改最多这么多条：再多学生也看不过来。
MAX_ITEMS = 50
MAX_TEXT = 2_000


@dataclass(frozen=True, slots=True)
class ReviewDraft:
    items: tuple[Mapping[str, object], ...]
    saved_at: str

    def value(self) -> dict[str, object]:
        return {"comments": [dict(item) for item in self.items], "savedAt": self.saved_at}


class DraftServer(Protocol):
    @property
    def store(self) -> ReplicaLogStore: ...

    def append_and_broadcast(
        self, log_id: str, expected_head: Position | None, records: tuple[ReplicatedRecord, ...]
    ) -> object: ...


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
        items.append({"text": text, **review_fields({key: entry for key, entry in item.items() if key != "text"})})
    return tuple(items)


class ReviewDrafts:
    def __init__(self, server: DraftServer, clock: Callable[[], str] = utc_now) -> None:
        self._server = server
        self._store = server.store
        self._clock = clock
        self._lock = threading.Lock()

    def get(self, teacher: str, request_record_id: str) -> ReviewDraft | None:
        records = read_all(self._store, draft_log_id(teacher, request_record_id))
        if not records or not isinstance(records[-1].data, Mapping) or records[-1].data.get("type") != DRAFTED:
            return None
        data = records[-1].data
        return ReviewDraft(checked_items(data.get("comments")), str(data.get("savedAt")))

    def save(self, teacher: str, request_record_id: str, comments: object) -> ReviewDraft:
        draft = ReviewDraft(checked_items(comments), self._clock())
        self._write(teacher, request_record_id, {"type": DRAFTED, "comments": draft.items, "savedAt": draft.saved_at})
        return draft

    def clear(self, teacher: str, request_record_id: str) -> None:
        self._write(teacher, request_record_id, {"type": CLEARED, "clearedAt": self._clock()})

    def _write(self, teacher: str, request_record_id: str, data: Mapping[str, object]) -> None:
        log_id = draft_log_id(teacher, request_record_id)
        with self._lock:
            parent = self._store.head(log_id)
            record = ReplicatedRecord(record_id_of(log_id, parent, (), data), log_id, parent, (), data)
            result = self._server.append_and_broadcast(log_id, parent, (record,))
            if getattr(result, "kind", None) != "accepted":
                raise RuntimeError(f"{log_id} changed during a locked append")
