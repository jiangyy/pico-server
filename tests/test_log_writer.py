"""唯一的写入口：并发时一条不丢，写成了一定通知，服务不开 HTTP 也能组装。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.bootstrap.services import build_services
from picopg.server.domains.drafts.protocol import decision_log_id, request_log_id, revision_log_id
from picopg.server.domains.drafts.worker import DraftRequestConsumer
from picopg.server.platform.persistence.reads import read_all
from picopg.server.platform.persistence.writer import LogWriter
from picopg.server.platform.workers import ServerWorkerThread


class LogWriterTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = FileReplicaLogStore(self.root / "replica")
        self.log = LogWriter(self.store)

    def test_concurrent_adds_are_all_kept_and_announced(self) -> None:
        heads: list[object] = []
        self.log.subscribe(lambda _log_id, head: heads.append(head))
        failures: list[BaseException] = []

        def write(who: int) -> None:
            try:
                for turn in range(20):
                    self.log.add("shared", {"who": who, "turn": turn})
            except BaseException as error:
                failures.append(error)

        threads = [threading.Thread(target=write, args=(who,)) for who in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        self.assertEqual(len(read_all(self.store, "shared")), 160)
        self.assertEqual(len(set(heads)), 160)

    def test_a_batch_is_announced_once_with_its_last_record(self) -> None:
        heard: list[object] = []
        self.log.subscribe(lambda log_id, head: heard.append((log_id, head)))
        records = self.log.add_all("owned", ({"n": 1}, {"n": 2}))
        self.assertEqual([record.parent for record in records], [None, records[0].position])
        self.assertEqual(heard, [("owned", records[-1].position)])

    def test_only_what_was_written_is_announced(self) -> None:
        record = self.log.add("owned", {"n": 1})
        heard: list[str] = []
        self.log.subscribe(lambda log_id, _head: heard.append(log_id))
        self.assertEqual(self.log.append("owned", None, (record,)).kind, "current")
        late = LogWriter(FileReplicaLogStore(self.root / "other")).add("owned", {"n": 2})
        self.assertEqual(self.log.append("owned", None, (late,)).kind, "changed")
        self.assertEqual(heard, [])

    def test_a_failing_listener_neither_fails_the_write_nor_hides_it_from_others(self) -> None:
        def broken(_log_id: str, _head: object) -> None:
            raise RuntimeError("listener")

        heard: list[str] = []
        self.log.subscribe(broken)
        self.log.subscribe(lambda log_id, _head: heard.append(log_id))
        with self.assertLogs("picopg.server", "ERROR"):
            self.log.add("owned", {"n": 1})
        self.assertEqual(heard, ["owned"])
        self.assertEqual(len(read_all(self.store, "owned")), 1)

    def test_a_worker_wakes_for_its_own_logs_and_for_the_code_a_request_waits_for(self) -> None:
        consumer = DraftRequestConsumer(self.log, ())
        self.assertTrue(consumer.follow(request_log_id("s", "hanoi", "A")))
        self.assertTrue(consumer.follow(revision_log_id("s", "hanoi", "A")))
        self.assertFalse(consumer.follow(decision_log_id("s", "hanoi")), "what it writes itself")
        self.assertFalse(consumer.follow("principal/s/analysis/A/evidence"))

    def test_every_consumer_of_a_worker_hears_of_the_log(self) -> None:
        heard: list[str] = []
        ran = threading.Event()

        class Consumer:
            def __init__(self, name: str) -> None:
                self.name = name

            def follow(self, _log_id: str) -> bool:
                heard.append(self.name)
                return True

            def run_once(self) -> None:
                if len(heard) == 2:
                    ran.set()

        worker = ServerWorkerThread((Consumer("a"), Consumer("b")))
        self.log.subscribe(worker.log_appended)
        worker.start()
        try:
            self.log.add("owned", {"n": 1})
            self.assertTrue(ran.wait(5))
        finally:
            worker.close()
        self.assertEqual(heard, ["a", "b"])


class ServicesTest(unittest.TestCase):
    def test_services_work_without_a_server_and_cannot_be_swapped_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            log = LogWriter(FileReplicaLogStore(root / "replica"))
            services = build_services(log, root / "packages", ["t1", "s1"])
            services.class_rosters.replace("c1", ["t1"], ["s1"])
            [mine] = services.teacher_workspace().classes_with_profiles("t1")
            self.assertEqual(mine["classId"], "c1")
            with self.assertRaises(FrozenInstanceError):
                services.live = None  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
