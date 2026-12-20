"""Incremental Replica Log cursor tracker for in-memory read projections."""

from __future__ import annotations

from collections.abc import Callable

from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord
from picopg.server.platform.persistence.reads import read_after


class LogCursorProjector:
    """Tracks per-log head cursors so projections only replay newly appended records."""

    def __init__(self) -> None:
        self._cursors: dict[str, Position] = {}

    def catch_up_log(
        self,
        store: ReplicaLogStore,
        log_id: str,
        apply: Callable[[ReplicatedRecord], None],
    ) -> int:
        after = self._cursors.get(log_id)
        records = read_after(store, log_id, after)
        if not records:
            return 0
        for record in records:
            apply(record)
            after = record.position
        if after is not None:
            self._cursors[log_id] = after
        return len(records)

    def advance(self, log_id: str, position: Position) -> None:
        self._cursors[log_id] = position

    def cursor(self, log_id: str) -> Position | None:
        return self._cursors.get(log_id)
