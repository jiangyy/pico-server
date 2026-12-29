"""学生自己的课堂记录：本人的设备读写，别人一概不行，下课以后不变。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import quote

from picopg.replica import Position, ReplicatedRecord, record_id_of
from picopg.server.bootstrap.app import build_server
from picopg.server.domains.auth.model import PrincipalSession

DEVICES = "principal/ana/lesson/l-1"
LAPTOP = f"{DEVICES}/laptop"


def _record(log_id: str, parent: Position | None, data: dict[str, object], *requires: Position) -> ReplicatedRecord:
    return ReplicatedRecord(record_id_of(log_id, parent, requires, data), log_id, parent, requires, data)


class LessonLogTest(unittest.TestCase):
    def setUp(self) -> None:
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.start()

    def start(self) -> None:
        self.server = build_server(Path(self._root.name), port=0, token="operator", principal_sessions=[
            PrincipalSession.create("ana", "laptop", "laptop", {}, ["drafts"]),
            PrincipalSession.create("ana", "pad", "pad", {}, ["drafts"]),
            PrincipalSession.create("ben", "laptop", "ben", {}, ["drafts"]),
            PrincipalSession.create("teacher", "web", "teacher", {}, []),
        ])
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=2)

        self.stop = stop

    def tearDown(self) -> None:
        self.stop()

    def ask(self, caller: str, method: str, log_id: str, rest: str, body: object = None) -> tuple[int, dict[str, object]]:
        connection = HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(
                method, f"/api/v1/replica/logs/{quote(log_id, safe='')}/{rest}",
                None if body is None else json.dumps(body),
                {"Authorization": f"Bearer {caller}", "Content-Type": "application/json"},
            )
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def write(self, caller: str, record: ReplicatedRecord) -> int:
        parent = None if record.parent is None else record.parent.to_value()
        return self.ask(caller, "POST", record.log_id, "records", {"expectedHead": parent, "records": [record.to_value()]})[0]

    def test_a_student_reads_and_writes_from_each_device_and_nobody_else_can(self) -> None:
        first = _record(LAPTOP, None, {"code": "print(1)"})
        self.assertEqual(self.write("laptop", first), 200)
        self.assertEqual(self.write("laptop", _record(DEVICES, None, {"replicaId": "laptop"}, first.position)), 200)
        for device in ("laptop", "pad"):
            for log_id in (LAPTOP, DEVICES):
                status, page = self.ask(device, "GET", log_id, "records")
                self.assertEqual((status, len(page["records"])), (200, 1), (device, log_id))
        self.assertEqual(self.write("pad", _record(LAPTOP, first.position, {"code": "x"})), 403, "one device writes one Log")
        for caller in ("ben", "teacher"):
            for log_id in (LAPTOP, DEVICES):
                self.assertEqual(self.ask(caller, "GET", log_id, "records")[0], 403)
                self.assertEqual(self.ask(caller, "GET", log_id, "head")[0], 403)
                self.assertEqual(self.write(caller, _record(log_id, None, {"code": "x"})), 403)

    def test_unknown_devices_and_other_shapes_are_not_exposed(self) -> None:
        for log_id in (f"{DEVICES}/phone", f"{LAPTOP}/more", "principal/ana/lesson", "principal/ana/lesson/", f"{DEVICES}/"):
            self.assertEqual(self.ask("laptop", "GET", log_id, "head")[0], 403, log_id)

    def test_the_records_are_still_there_after_a_restart(self) -> None:
        first = _record(LAPTOP, None, {"code": "print(1)"})
        self.write("laptop", first)
        self.stop()
        self.start()
        self.assertEqual(self.ask("pad", "GET", LAPTOP, "records")[1]["records"], [first.to_value()])
        self.assertEqual(self.write("laptop", _record(LAPTOP, first.position, {"code": "print(2)"})), 200)

    def test_only_the_device_itself_can_be_granted_its_log(self) -> None:
        for log_id in (DEVICES, f"{DEVICES}/pad", "principal/ben/lesson/l-1/laptop"):
            with self.assertRaises(ValueError, msg=log_id):
                build_server(Path(self._root.name) / "other", port=0, token="operator", principal_sessions=[
                    PrincipalSession.create("ana", "laptop", "laptop", {log_id: "append"}, ["drafts"]),
                ])


if __name__ == "__main__":
    unittest.main()
