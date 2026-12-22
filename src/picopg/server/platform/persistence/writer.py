"""The one way Records enter the Store while the Server runs: append, then tell whoever follows that Log."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence

from picopg.replica import (
    AppendResult,
    Position,
    ReplicaLogStore,
    ReplicatedRecord,
    record_id_of,
)

logger = logging.getLogger("picopg.server")

#: 一个 Log 往前走了：它的名字和新的头。
LogListener = Callable[[str, Position | None], None]


class LogWriter:
    """所有写入都经过这里：客户端复制来的、服务写的、后台线程写的。

    锁只保证“读头、接上去”不被别的写入插进来。先读再决定写不写的规则（同一门课只收一份作业）由各服务自己的锁保证。
    整个 Store 一把锁：Store 落盘本来就是一次一个，分 Log 加锁快不了。
    """

    def __init__(self, store: ReplicaLogStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._listeners: tuple[LogListener, ...] = ()

    def subscribe(self, listener: LogListener) -> None:
        """每次写成以后在写的那个线程里叫它，写的人等它回来：要快，至多再记一条 Log。"""
        with self._lock:
            self._listeners = (*self._listeners, listener)

    def append(
        self,
        log_id: str,
        expected_head: Position | None,
        records: tuple[ReplicatedRecord, ...],
    ) -> AppendResult:
        """写的人自己知道接在哪里；头已经变了就不写，由他决定怎么办。"""
        with self._lock:
            result = self.store.append(log_id, expected_head, records)
        self._announce(log_id, result)
        return result

    def add(self, log_id: str, data: Mapping[str, object]) -> ReplicatedRecord:
        """接在此刻的头后面写一条。"""
        return self.add_all(log_id, (data,))[0]

    def add_all(
        self, log_id: str, payloads: Sequence[Mapping[str, object]]
    ) -> tuple[ReplicatedRecord, ...]:
        """接在此刻的头后面一次写几条：要么全写进去，要么一条都没有。"""
        with self._lock:
            head = parent = self.store.head(log_id)
            records: list[ReplicatedRecord] = []
            for data in payloads:
                record = ReplicatedRecord(
                    record_id_of(log_id, parent, (), data), log_id, parent, (), data
                )
                records.append(record)
                parent = record.position
            result = self.store.append(log_id, head, tuple(records))
        if result.kind != "accepted":
            raise RuntimeError(f"{log_id} was written without the LogWriter")
        self._announce(log_id, result)
        return tuple(records)

    def _announce(self, log_id: str, result: AppendResult) -> None:
        if result.kind != "accepted":
            return
        for listener in self._listeners:
            try:
                listener(log_id, result.head)
            except Exception:
                # 记录已经落盘：通知出错不能让写的人以为没写成，也不能挡住别的订阅者。
                logger.exception("a listener failed on %s", log_id)
