"""真的 Server 进程在几个人同时写的时候被 kill -9：回答过“收下了”的每一条都还在，存储照常打开。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection, HTTPException
from itertools import count
from pathlib import Path
from urllib.parse import quote

from picopg.replica import Position, ReplicatedRecord, record_id_of
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.domains.drafts.protocol import revision_log_id

SOURCE = Path(__file__).parents[1] / "src"
WRITERS = [f"s{index}" for index in range(8)]
ROUNDS = 3
#: 收下这么多批就杀：按进度，不按时间。
BATCHES = 60
#: 跨过几个内存页，写到一半被杀才看得出来；行分隔符可以原样出现在学生的代码里。
TEXT = "第一行\u2028第二行\u2029第三行\u0085\n" * 400


def _batch(log_id: str, parent: Position | None, numbers: count) -> tuple[ReplicatedRecord, ...]:
    records = []
    for _ in range(3):
        data = {"number": next(numbers), "source": TEXT}
        record = ReplicatedRecord(record_id_of(log_id, parent, (), data), log_id, parent, (), data)
        records.append(record)
        parent = record.position
    return tuple(records)


class KillTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.principals = self.root / "principals.json"
        self.principals.write_text(json.dumps([
            {"principalId": name, "replicaId": "web", "token": name, "capabilities": ["drafts"]} for name in WRITERS
        ]), encoding="utf-8")
        self.numbers = count()
        self.accepted: list[Position] = []

    def start(self) -> tuple[subprocess.Popen[str], int]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("PICOPG_")}
        server = subprocess.Popen(
            [sys.executable, "-m", "picopg.server", "--port", "0", "--data", str(self.root / "data"),
             "--principal-config", str(self.principals), "--token", "operator"],
            env={**env, "PYTHONPATH": str(SOURCE)}, stderr=subprocess.PIPE, text=True,
        )
        assert server.stderr is not None
        self.addCleanup(server.stderr.close)
        said = []
        for line in server.stderr:
            said.append(line)
            if "listening on" in line:
                # 之后的请求日志也要有人读，不然管道满了 Server 会停在写日志上。
                threading.Thread(target=server.stderr.read, daemon=True).start()
                return server, int(line.split("listening on http://127.0.0.1:")[1].split()[0])
        raise AssertionError("the server did not start:\n" + "".join(said))

    def write_until_killed(self, port: int, name: str, head: Position | None, progress: threading.Semaphore) -> None:
        log_id = revision_log_id(name, "lesson", "web")
        while True:
            batch = _batch(log_id, head, self.numbers)
            connection = HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                connection.request("POST", f"/api/v1/replica/logs/{quote(log_id, safe='')}/records", json.dumps({
                    "expectedHead": None if head is None else head.to_value(),
                    "records": [record.to_value() for record in batch],
                }), {"Authorization": f"Bearer {name}", "Content-Type": "application/json"})
                response = connection.getresponse()
                answer = json.loads(response.read())
            except (OSError, HTTPException, ValueError):
                return
            finally:
                connection.close()
            if answer.get("kind") != "accepted":
                self.refused.append(answer)
                progress.release(BATCHES)
                return
            self.accepted.extend(record.position for record in batch)
            head = batch[-1].position
            progress.release()

    def test_everything_accepted_survives_a_kill(self) -> None:
        heads: dict[str, Position | None] = dict.fromkeys(WRITERS)
        for _ in range(ROUNDS):
            self.refused: list[object] = []
            server, port = self.start()
            progress = threading.Semaphore(0)
            writers = [
                threading.Thread(target=self.write_until_killed, args=(port, name, heads[name], progress))
                for name in WRITERS
            ]
            try:
                for writer in writers:
                    writer.start()
                for _ in range(BATCHES):
                    assert progress.acquire(timeout=20), "the writers stopped"
            finally:
                server.kill()
                server.wait()
                for writer in writers:
                    writer.join()
            self.assertEqual(self.refused, [])
            store = FileReplicaLogStore(self.root / "data" / "replica")
            lost = [position for position in self.accepted if not store.has(position)]
            self.assertEqual(lost, [])
            # 没等到回答的那一批可能已经写下：从存储里的头接着写，和客户端重连后一样。
            heads = {name: store.head(revision_log_id(name, "lesson", "web")) for name in WRITERS}


if __name__ == "__main__":
    unittest.main()
