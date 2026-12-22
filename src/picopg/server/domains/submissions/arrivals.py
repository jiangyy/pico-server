"""When the Server first held each Submission request, kept beside the requests so no delay or restart moves it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from threading import Lock

from picopg.replica import Position
from picopg.server.domains.assignments.protocol import parse_time, time_value
from picopg.server.domains.submissions.logs import arrival_log
from picopg.server.platform.persistence.reads import read_all
from picopg.server.platform.persistence.writer import LogWriter


class Arrivals:
    """每条记录说“到这一条为止的请求，此刻都已收到”；一条请求的收到时刻由最早覆盖它的那条决定，之后不再变。"""

    def __init__(self, log: LogWriter, clock: Callable[[], datetime]) -> None:
        self._log = log
        self._clock = clock
        self._lock = Lock()
        self._known: dict[str, dict[str, datetime]] = {}

    def at(self, request: Position) -> datetime:
        """它是什么时候收到的；还没记过就是此刻，并且记下来。"""
        with self._lock:
            known = self._known.get(request.log_id)
            if known is None:
                known = self._known[request.log_id] = self._load(request.log_id)
            if request.record_id not in known:
                now = time_value(self._clock())
                self._log.add(arrival_log(request.log_id), {
                    "type": "submission.received", "through": request.record_id, "receivedAt": now,
                })
                self._cover(known, request, parse_time(now, "receivedAt"))
            return known[request.record_id]

    def _load(self, request_log: str) -> dict[str, datetime]:
        known: dict[str, datetime] = {}
        for record in read_all(self._log.store, arrival_log(request_log)):
            through = Position(request_log, record.data["through"])
            self._cover(known, through, parse_time(record.data["receivedAt"], "receivedAt"))
        return known

    def _cover(self, known: dict[str, datetime], through: Position, at: datetime) -> None:
        position: Position | None = through
        while position is not None and position.record_id not in known:
            known[position.record_id] = at
            record = self._log.store.record(position)
            position = None if record is None else record.parent
