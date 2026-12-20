"""Unified locked append helper for server-owned Replica Logs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol

from picopg.replica import Position, ReplicaLogStore, ReplicatedRecord, record_id_of


class AppendServer(Protocol):
    @property
    def store(self) -> ReplicaLogStore: ...

    def append_and_broadcast(
        self,
        log_id: str,
        expected_head: Position | None,
        records: tuple[ReplicatedRecord, ...],
    ) -> object: ...


def append_locked(
    server: AppendServer,
    log_id: str,
    data: Mapping[str, object],
    *,
    requires: tuple[Position, ...] = (),
) -> ReplicatedRecord:
    """Append a single record to a server-serialized Log and assert optimistic head match."""
    parent = server.store.head(log_id)
    record = ReplicatedRecord(
        record_id_of(log_id, parent, requires, data),
        log_id,
        parent,
        requires,
        data,
    )
    result = server.append_and_broadcast(log_id, parent, (record,))
    if getattr(result, "kind", None) != "accepted":
        raise RuntimeError(f"{log_id} changed during a locked append")
    return record


def append_batch_locked(
    server: AppendServer,
    log_id: str,
    payloads: Sequence[Mapping[str, object]],
) -> tuple[ReplicatedRecord, ...]:
    """Append a contiguous chain of records atomically under a domain lock."""
    parent = server.store.head(log_id)
    records: list[ReplicatedRecord] = []
    for data in payloads:
        previous = records[-1].position if records else parent
        records.append(
            ReplicatedRecord(
                record_id_of(log_id, previous, (), data),
                log_id,
                previous,
                (),
                data,
            )
        )
    batch = tuple(records)
    result = server.append_and_broadcast(log_id, parent, batch)
    if getattr(result, "kind", None) != "accepted":
        raise RuntimeError(f"{log_id} changed during a locked append")
    return batch
