"""Unit tests for server.platform primitives: Router, guards, appender, projector, and SSE queue."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.platform.http.errors import HttpError
from picopg.server.platform.http.guards import (
    require_authenticated,
    require_operator,
    require_teacher,
)
from picopg.server.platform.http.router import Router
from picopg.server.platform.http.sse import BoundedEventQueue
from picopg.server.platform.persistence.appender import append_locked
from picopg.server.platform.persistence.packages import FilePackageStore, version_id
from picopg.server.platform.persistence.projector import LogCursorProjector


@dataclass
class _FakeIdentity:
    principal_id: str
    replica_id: str = "web"
    capabilities: frozenset[str] = frozenset()


class _FakeExchange:
    def __init__(
        self,
        method: str,
        path: str,
        identity: _FakeIdentity | None = None,
        operator: bool = False,
    ) -> None:
        self.method = method
        self.path = path
        self._identity = identity
        self._operator = operator
        self.response: tuple[int, object] | None = None
        self.err: tuple[int, str, str] | None = None

    def authenticated_replica(self) -> _FakeIdentity | None:
        return self._identity

    def operator_authorized(self) -> bool:
        return self._operator

    def send_no_store_json(self, status: int, payload: object) -> None:
        self.response = (status, payload)

    def error(self, status: int, code: str, message: str) -> None:
        self.err = (status, code, message)


class _FakeAppendServer:
    def __init__(self, store: FileReplicaLogStore) -> None:
        self.store = store
        self.broadcasts: list[str] = []

    def append_and_broadcast(self, log_id, expected_head, records):
        result = self.store.append(log_id, expected_head, records)
        if result.kind == "accepted":
            self.broadcasts.append(log_id)
        return result


class PlatformTest(unittest.TestCase):
    def test_router_matches_templates_decodes_params_and_separates_404_from_405(self) -> None:
        class DomainError(ValueError):
            pass

        router = Router(error_map={DomainError: (400, "domain.invalid")})
        router.get(
            "/api/v1/items/{item_id}",
            lambda req, params: req.send_no_store_json(200, {"id": params["item_id"]}),
        )
        router.post(
            "/api/v1/items/{item_id}",
            lambda _req, _params: (_ for _ in ()).throw(DomainError("bad payload")),
        )

        miss = _FakeExchange("GET", "/api/v1/other")
        self.assertFalse(router.dispatch(miss))

        empty_param = _FakeExchange("GET", "/api/v1/items/")
        self.assertFalse(router.dispatch(empty_param))

        ok = _FakeExchange("GET", "/api/v1/items/hello%2Fworld")
        self.assertTrue(router.dispatch(ok))
        self.assertEqual(ok.response, (200, {"id": "hello/world"}))

        wrong_method = _FakeExchange("DELETE", "/api/v1/items/abc")
        self.assertTrue(router.dispatch(wrong_method))
        self.assertEqual(wrong_method.err, (405, "method.not_allowed", "method not allowed"))

        domain_err = _FakeExchange("POST", "/api/v1/items/abc")
        self.assertTrue(router.dispatch(domain_err))
        self.assertEqual(domain_err.err, (400, "domain.invalid", "bad payload"))

    def test_the_most_literal_template_wins_whatever_the_registration_order(self) -> None:
        router = Router()
        router.get("/lessons/{run}", lambda req, params: req.send_no_store_json(200, dict(params)))
        router.get("/lessons/published", lambda req, _params: req.send_no_store_json(200, "published"))
        for path, answer in (("/lessons/published", "published"), ("/lessons/r1", {"run": "r1"})):
            exchange = _FakeExchange("GET", path)
            self.assertTrue(router.dispatch(exchange))
            self.assertEqual(exchange.response, (200, answer))

    def test_the_most_specific_error_wins_and_an_unmapped_one_is_not_swallowed(self) -> None:
        class Missing(ValueError):
            pass

        raised: list[Exception] = []

        def fail(_req, _params) -> None:
            raise raised[-1]

        router = Router(error_map={ValueError: (400, "bad"), Missing: (404, "missing", "nothing here")})
        router.get("/x", fail)
        for error, answer in (
            (ValueError("why"), (400, "bad", "why")),
            (Missing("/private/path"), (404, "missing", "nothing here")),
            (HttpError(413, "big", "too big"), (413, "big", "too big")),
        ):
            raised.append(error)
            exchange = _FakeExchange("GET", "/x")
            self.assertTrue(router.dispatch(exchange))
            self.assertEqual(exchange.err, answer)
        raised.append(KeyError("bug"))
        with self.assertRaises(KeyError):
            router.dispatch(_FakeExchange("GET", "/x"))

    def test_guards_distinguish_401_unauthenticated_from_403_forbidden(self) -> None:
        anon = _FakeExchange("GET", "/api/v1/teacher/courses", identity=None)
        with self.assertRaises(HttpError) as ctx:
            require_authenticated(anon)  # type: ignore[arg-type]
        self.assertEqual((ctx.exception.status, ctx.exception.code), (401, "auth.required"))

        student = _FakeExchange("GET", "/api/v1/teacher/courses", identity=_FakeIdentity("s1"))
        with self.assertRaises(HttpError) as ctx2:
            require_teacher(student, lambda principal: principal == "t1")  # type: ignore[arg-type]
        self.assertEqual((ctx2.exception.status, ctx2.exception.code), (403, "teacher.forbidden"))

        teacher = _FakeExchange("GET", "/api/v1/teacher/courses", identity=_FakeIdentity("t1"))
        self.assertEqual(
            require_teacher(teacher, lambda principal: principal == "t1").principal_id,  # type: ignore[arg-type]
            "t1",
        )

        with self.assertRaises(HttpError) as ctx3:
            require_operator(student)  # type: ignore[arg-type]
        self.assertEqual(ctx3.exception.status, 401)

    def test_append_locked_and_cursor_projector_replay_only_new_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FileReplicaLogStore(root / "replica")
            server = _FakeAppendServer(store)
            projector = LogCursorProjector()
            seen: list[int] = []

            append_locked(server, "class/c1/events", {"n": 1})
            append_locked(server, "class/c1/events", {"n": 2})
            self.assertEqual(
                projector.catch_up_log(store, "class/c1/events", lambda rec: seen.append(rec.data["n"])),
                2,
            )
            self.assertEqual(seen, [1, 2])
            self.assertEqual(
                projector.catch_up_log(store, "class/c1/events", lambda rec: seen.append(rec.data["n"])),
                0,
            )
            append_locked(server, "class/c1/events", {"n": 3})
            self.assertEqual(
                projector.catch_up_log(store, "class/c1/events", lambda rec: seen.append(rec.data["n"])),
                1,
            )
            self.assertEqual(seen, [1, 2, 3])

            packages = FilePackageStore(root / "pkgs")
            payload = b'{"hello":"world"}'
            vid = version_id(payload)
            packages.put("demo-slug", vid, payload)
            self.assertEqual(packages.read("demo-slug", vid), payload)

    def test_bounded_event_queue_sets_overflow_without_blocking(self) -> None:
        q: BoundedEventQueue[str] = BoundedEventQueue(2)
        q.offer("a")
        q.offer("b")
        self.assertFalse(q.overflowed.is_set())
        q.offer("c")
        self.assertTrue(q.overflowed.is_set())


if __name__ == "__main__":
    unittest.main()
