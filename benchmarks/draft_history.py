"""一份草稿改了很多次以后，服务器再处理一条“推进共享版本”要多久：走真实的 DraftRequestConsumer 和落盘。"""

from __future__ import annotations

import argparse
import statistics
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from picopg.replica import Position, ReplicatedRecord, record_id_of  # noqa: E402
from picopg.replica.file_store import FileReplicaLogStore  # noqa: E402
from picopg.server.domains.drafts.protocol import (  # noqa: E402
    decision_log_id,
    project_draft,
    replayed_command,
    request_log_id,
    revision_log_id,
)
from picopg.server.domains.drafts.worker import DraftRequestConsumer  # noqa: E402
from picopg.server.platform.persistence.reads import read_all  # noqa: E402
from picopg.server.platform.persistence.writer import LogWriter  # noqa: E402

DRAFT = {"draftId": "hanoi", "replicaId": "device"}
REVISIONS = revision_log_id("student", "hanoi", "device")
REQUESTS = request_log_id("student", "hanoi", "device")
DECISIONS = decision_log_id("student", "hanoi")


class Device:
    """一台一直在编辑的设备：和真实客户端一样，每存一版就请求一次推进。"""

    def __init__(self, source_bytes: int) -> None:
        self._padding = "# " + "x" * source_bytes + "\n"
        self.revisions: list[ReplicatedRecord] = []
        self.requests: list[ReplicatedRecord] = []
        self.decisions: list[ReplicatedRecord] = []
        first = self._save()
        self.decide({"type": "draft.started", "draftId": "hanoi", "head": first.to_value()})
        begin = self._request((first,), {
            "type": "draft.beginEditing", "commandId": f"begin:{first.record_id}",
            "expectedHead": first.to_value(), "expectedEpoch": 0,
        })
        self.decide({
            "type": "draft.editingStarted", "draftId": "hanoi", "writer": "device", "epoch": 1,
            "commandId": f"begin:{first.record_id}", "request": begin.to_value(),
        })

    def _save(self) -> Position:
        base = self.revisions[-1].position if self.revisions else None
        data = {
            "type": "draft.revised", **DRAFT, "base": None if base is None else base.to_value(),
            "source": f"{self._padding}print({len(self.revisions)})\n",
        }
        return _add(self.revisions, REVISIONS, (), data)

    def _request(self, requires: tuple[Position, ...], data: dict[str, object]) -> Position:
        return _add(self.requests, REQUESTS, requires, {**DRAFT, **data})

    def decide(self, data: dict[str, object]) -> None:
        _add(self.decisions, DECISIONS, (), data)

    def edit(self) -> dict[str, object]:
        """存一版并请求推进；返回服务器应当写下的决定。"""
        base = self.revisions[-1].position
        head = self._save()
        command = f"advance:{head.record_id}"
        request = self._request((base, head), {
            "type": "draft.advance", "commandId": command, "expectedHead": base.to_value(),
            "expectedEpoch": 1, "targetHead": head.to_value(),
        })
        return {
            "type": "draft.advanced", "draftId": "hanoi", "commandId": command,
            "request": request.to_value(), "head": head.to_value(), "writer": "device", "epoch": 1,
        }


def _add(
    log: list[ReplicatedRecord], log_id: str, requires: tuple[Position, ...], data: dict[str, object]
) -> Position:
    parent = log[-1].position if log else None
    log.append(ReplicatedRecord(record_id_of(log_id, parent, requires, data), log_id, parent, requires, data))
    return log[-1].position


def _ms(work: Callable[[], object]) -> float:
    started = perf_counter()
    work()
    return (perf_counter() - started) * 1_000


def measure(history: int, samples: int, source_bytes: int, replay: bool) -> dict[str, float]:
    with tempfile.TemporaryDirectory(prefix="picopg-draft-history-") as raw:
        root = Path(raw)
        store = FileReplicaLogStore(root / "replica")
        device = Device(source_bytes)
        while len(device.decisions) < history:
            device.decide(device.edit())
        for log in (device.revisions, device.requests, device.decisions):
            assert store.append(log[0].log_id, None, tuple(log)).kind == "accepted"

        reopened: list[FileReplicaLogStore] = []
        found = {"open_store": _ms(lambda: reopened.append(FileReplicaLogStore(root / "replica")))}
        store = reopened[0]
        log = LogWriter(store)
        checkpoint = root / "drafts.json"
        if replay:
            # checkpoint 丢了：全部历史请求重放一遍。
            replaying = DraftRequestConsumer(log, (REQUESTS,), checkpoint)
            found["lost_checkpoint"] = _ms(replaying.run_once)
            assert store.head(DECISIONS) == device.decisions[-1].position
        else:
            checkpoint.write_text(
                f'{{"{REQUESTS}": {{"logId": "{REQUESTS}", "recordId": "{device.requests[-1].id}"}}}}'
            )

        consumer = DraftRequestConsumer(log, (REQUESTS,), checkpoint)
        times: list[float] = []
        for _ in range(samples):
            device.edit()
            for written in (device.revisions[-1], device.requests[-1]):
                assert store.append(written.log_id, written.parent, (written,)).kind == "accepted"
            outcome: list[object] = []
            times.append(_ms(lambda into=outcome: into.extend(consumer.run_once())))
            [(_position, result)] = outcome
            assert result.kind == "accepted" and result.ref.head == device.revisions[-1].position
        found["first_command"] = times[0]
        found["command_p50"] = statistics.median(times[1:])
        found["command_max"] = max(times[1:])

        def stage(work: Callable[[], object]) -> float:
            return statistics.median(_ms(work) for _ in range(5))

        records = read_all(store, DECISIONS)
        found["read_all"] = stage(lambda: read_all(store, DECISIONS))
        found["project"] = stage(lambda: project_draft(records))
        found["scan_new"] = stage(lambda: replayed_command(records, "never"))
        last = records[-1].data["commandId"]
        found["scan_repeated"] = stage(lambda: replayed_command(records, last))
        scratch: list[ReplicatedRecord] = []
        for _ in range(9):
            _add(scratch, "scratch", (), dict(device.decisions[-1].data))
        found["append_fsync"] = statistics.median(
            _ms(lambda item=item: store.append("scratch", item.parent, (item,))) for item in scratch
        )
        return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", default="100,1000,10000")
    parser.add_argument("--samples", type=int, default=21)
    parser.add_argument("--source-bytes", type=int, default=1500)
    parser.add_argument("--replay-up-to", type=int, default=1000, help="历史不超过这么长时，也测丢了 checkpoint 的重放")
    args = parser.parse_args()
    print("all times in ms")
    for count in (int(value) for value in args.decisions.split(",")):
        found = measure(count, args.samples, args.source_bytes, count <= args.replay_up_to)
        print(count, " ".join(f"{name}={value:.2f}" for name, value in found.items()), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
