from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from picopg.server.platform.persistence.writer import LogWriter
from picopg.replica import Position, ReplicatedRecord, record_id_of
from picopg.replica.file_store import FileReplicaLogStore
from picopg.server.domains.auth.model import (
    PrincipalLogAuthorization,
    PrincipalSession,
    StaticReplicaDirectory,
)
from picopg.server.domains.drafts.authority import DraftAuthority
from picopg.server.domains.drafts.protocol import (
    DraftLogRule,
    decision_log_id,
    project_draft,
    request_log_id,
    revision_log_id,
)
from picopg.server.domains.drafts.worker import DraftRequestConsumer
from picopg.server.platform.persistence.reads import read_all
from picopg.server.domains.content.releases import PlaygroundLogRule
from picopg.server.domains.submissions.logs import (
    SubmissionLogRule,
    result_log as submission_result_log,
)
from picopg.server.domains.submissions.worker import SubmissionRequestConsumer


def record(
    log_id: str,
    parent: Position | None,
    requires: tuple[Position, ...],
    data: dict[str, object],
) -> ReplicatedRecord:
    return ReplicatedRecord(record_id_of(log_id, parent, requires, data), log_id, parent, requires, data)


def append(store: FileReplicaLogStore, value: ReplicatedRecord) -> Position:
    result = store.append(value.log_id, value.parent, (value,))
    assert result.kind == "accepted"
    return value.position


def draft_rejections_are_durable(root: Path) -> None:
    store = FileReplicaLogStore(root)
    principal_id = "user"
    draft_id = "lesson"
    origin_log = revision_log_id(principal_id, draft_id, "origin")
    initial = append(store, record(origin_log, None, (), {
        "type": "draft.revised", "draftId": draft_id, "replicaId": "origin",
        "source": "print(0)", "base": None,
    }))
    requests: list[str] = []
    request_heads: dict[str, Position] = {}
    for replica_id in ("A", "B"):
        log_id = request_log_id(principal_id, draft_id, replica_id)
        requests.append(log_id)
        request_heads[replica_id] = append(store, record(log_id, None, (initial,), {
            "type": "draft.beginEditing", "commandId": f"begin-{replica_id}",
            "draftId": draft_id, "replicaId": replica_id,
            "expectedHead": initial.to_value(), "expectedEpoch": 0,
        }))

    consumer = DraftRequestConsumer(LogWriter(store), tuple(requests))
    outcomes = consumer.run_once()
    assert [result.kind for _, result in outcomes] == ["accepted", "activeElsewhere"]
    decisions = store.read(decision_log_id(principal_id, draft_id), None, 10).records
    assert [decision.data["type"] for decision in decisions] == [
        "draft.started", "draft.editingStarted", "draft.rejected",
    ]
    assert decisions[-1].data["reason"] == "activeElsewhere"

    b_revision = append(store, record(revision_log_id(principal_id, draft_id, "B"), None, (initial,), {
        "type": "draft.revised", "draftId": draft_id, "replicaId": "B",
        "source": "print('B')", "base": initial.to_value(),
    }))
    append(store, record(request_log_id(principal_id, draft_id, "A"), request_heads["A"], (initial, b_revision), {
        "type": "draft.takeover", "commandId": "foreign-target",
        "draftId": draft_id, "replicaId": "A", "expectedHead": initial.to_value(),
        "expectedEpoch": 1, "targetHead": b_revision.to_value(),
    }))
    invalid = consumer.run_once()
    assert len(invalid) == 1 and invalid[0][1].kind == "invalid"
    decisions = store.read(decision_log_id(principal_id, draft_id), None, 10).records
    assert decisions[-1].data["type"] == "draft.rejected"
    assert decisions[-1].data["reason"] == "invalid"

    other_draft_rev = append(store, record(revision_log_id(principal_id, "other", "A"), None, (), {
        "type": "draft.revised", "draftId": "other", "replicaId": "A",
        "source": "print('other')", "base": None,
    }))
    req_head_2 = append(store, record(request_log_id(principal_id, draft_id, "A"), store.head(request_log_id(principal_id, draft_id, "A")), (initial, other_draft_rev), {
        "type": "draft.takeover", "commandId": "wrong-draft-target",
        "draftId": draft_id, "replicaId": "A", "expectedHead": initial.to_value(),
        "expectedEpoch": 1, "targetHead": other_draft_rev.to_value(),
    }))
    wrong_draft = consumer.run_once()
    assert len(wrong_draft) == 1 and wrong_draft[0][1].kind == "invalid"
    decisions = store.read(decision_log_id(principal_id, draft_id), None, 10).records
    assert decisions[-1].data["type"] == "draft.rejected"
    assert decisions[-1].data["commandId"] == "wrong-draft-target"

    not_revision = append(store, record("principal/user/other/log", None, (), {"type": "unrelated"}))
    append(store, record(request_log_id(principal_id, draft_id, "A"), req_head_2, (initial, not_revision), {
        "type": "draft.takeover", "commandId": "non-revision-target",
        "draftId": draft_id, "replicaId": "A", "expectedHead": initial.to_value(),
        "expectedEpoch": 1, "targetHead": not_revision.to_value(),
    }))
    non_rev = consumer.run_once()
    assert len(non_rev) == 1 and non_rev[0][1].kind == "invalid"
    decisions = store.read(decision_log_id(principal_id, draft_id), None, 10).records
    assert decisions[-1].data["type"] == "draft.rejected"
    assert decisions[-1].data["commandId"] == "non-revision-target"

    head = store.head(decision_log_id(principal_id, draft_id))
    replayed = DraftRequestConsumer(LogWriter(store), tuple(requests)).run_once()
    assert [result.kind for _, result in replayed] == ["current", "invalid", "invalid", "invalid", "activeElsewhere"]
    assert store.head(decision_log_id(principal_id, draft_id)) == head


def a_restart_does_not_replay_old_requests(root: Path) -> None:
    store = FileReplicaLogStore(root / "replica")
    principal_id, draft_id = "user", "lesson"
    initial = append(store, record(revision_log_id(principal_id, draft_id, "A"), None, (), {
        "type": "draft.revised", "draftId": draft_id, "replicaId": "A", "source": "print(0)", "base": None,
    }))
    a_log, b_log = request_log_id(principal_id, draft_id, "A"), request_log_id(principal_id, draft_id, "B")
    begin = append(store, record(a_log, None, (initial,), {
        "type": "draft.beginEditing", "commandId": "begin-1", "draftId": draft_id, "replicaId": "A",
        "expectedHead": initial.to_value(), "expectedEpoch": 0,
    }))
    # A 又点了一次开始编辑：结果是 current，不写任何决定。
    append(store, record(a_log, begin, (initial,), {
        "type": "draft.beginEditing", "commandId": "begin-2", "draftId": draft_id, "replicaId": "A",
        "expectedHead": initial.to_value(), "expectedEpoch": 1,
    }))
    checkpoint = root / "workers" / "drafts.json"
    assert [result.kind for _, result in DraftRequestConsumer(LogWriter(store), (a_log, b_log), checkpoint=checkpoint).run_once()] == ["accepted", "current"]
    b_revision = append(store, record(revision_log_id(principal_id, draft_id, "B"), None, (initial,), {
        "type": "draft.revised", "draftId": draft_id, "replicaId": "B", "source": "print('B')", "base": initial.to_value(),
    }))
    append(store, record(b_log, None, (initial, b_revision), {
        "type": "draft.takeover", "commandId": "take", "draftId": draft_id, "replicaId": "B",
        "expectedHead": initial.to_value(), "expectedEpoch": 1, "targetHead": b_revision.to_value(),
    }))
    assert [result.kind for _, result in DraftRequestConsumer(LogWriter(store), (a_log, b_log), checkpoint=checkpoint).run_once()] == ["accepted"]
    head = store.head(decision_log_id(principal_id, draft_id))
    # 重启：从 checkpoint 接着做，不在 B 接手之后的状态下重放 A 的 begin-2（那会追加一条多余的拒绝）。
    assert DraftRequestConsumer(LogWriter(store), (a_log, b_log), checkpoint=checkpoint).run_once() == ()
    assert store.head(decision_log_id(principal_id, draft_id)) == head


def draft_transitions_and_faults_are_visible(root: Path) -> None:
    store = FileReplicaLogStore(root)
    authority = DraftAuthority(LogWriter(store))
    principal_id = "user"
    draft_id = "lesson"

    def projected():
        return project_draft(read_all(store, decision_log_id(principal_id, draft_id)))

    revision_a = revision_log_id(principal_id, draft_id, "A")
    request_a = request_log_id(principal_id, draft_id, "A")
    initial = append(store, record(revision_a, None, (), {
        "type": "draft.revised", "draftId": draft_id, "replicaId": "A",
        "source": "print(0)", "base": None,
    }))
    begin = append(store, record(request_a, None, (initial,), {
        "type": "draft.beginEditing", "commandId": "begin-A",
        "draftId": draft_id, "replicaId": "A",
        "expectedHead": initial.to_value(), "expectedEpoch": 0,
    }))
    began = authority.handle(begin)
    assert began.kind == "accepted" and began.ref == projected()

    advanced = append(store, record(revision_a, initial, (), {
        "type": "draft.revised", "draftId": draft_id, "replicaId": "A",
        "source": "print(1)", "base": initial.to_value(),
    }))
    advance = append(store, record(request_a, begin, (initial, advanced), {
        "type": "draft.advance", "commandId": "advance-A",
        "draftId": draft_id, "replicaId": "A",
        "expectedHead": initial.to_value(), "expectedEpoch": 1,
        "targetHead": advanced.to_value(),
    }))
    advanced_result = authority.handle(advance)
    assert advanced_result.kind == "accepted"
    assert advanced_result.ref is not None and advanced_result.ref.head == advanced
    assert advanced_result.ref == projected()

    revision_b = revision_log_id(principal_id, draft_id, "B")
    request_b = request_log_id(principal_id, draft_id, "B")
    takeover_head = append(store, record(revision_b, None, (advanced,), {
        "type": "draft.revised", "draftId": draft_id, "replicaId": "B",
        "source": "print(2)", "base": advanced.to_value(),
    }))
    takeover = append(store, record(request_b, None, (advanced, takeover_head), {
        "type": "draft.takeover", "commandId": "takeover-B",
        "draftId": draft_id, "replicaId": "B",
        "expectedHead": advanced.to_value(), "expectedEpoch": 1,
        "targetHead": takeover_head.to_value(),
    }))
    takeover_result = authority.handle(takeover)
    assert takeover_result.kind == "accepted"
    assert takeover_result.ref is not None
    assert takeover_result.ref.writer == "B" and takeover_result.ref.epoch == 2
    assert takeover_result.ref == projected()
    replayed = authority.handle(takeover)
    assert replayed.kind == "current" and replayed.decision == takeover_result.decision

    decision_log = decision_log_id(principal_id, draft_id)
    decision_head = store.head(decision_log)
    assert decision_head is not None
    append(store, record(decision_log, decision_head, (), {
        "type": "broken", "draftId": draft_id,
        "commandId": "broken", "epoch": 2,
    }))
    next_request = append(store, record(request_b, takeover, (takeover_head,), {
        "type": "draft.beginEditing", "commandId": "after-broken",
        "draftId": draft_id, "replicaId": "B",
        "expectedHead": takeover_head.to_value(), "expectedEpoch": 2,
    }))
    try:
        authority.handle(next_request)
    except ValueError as error:
        assert str(error) == "decision type is invalid"
    else:
        raise AssertionError("invalid Decision Log was hidden as a command rejection")


def replica_grants_are_fenced() -> None:
    valid = PrincipalSession.create("user", "A", "token", {
        "principal/user/draft/lesson/revision/A": "append",
        "principal/user/draft/lesson/request/A": "append",
        "principal/user/submission/A/requests": "append",
        "principal/user/submission/A/results": "read",
    })
    rules = (PlaygroundLogRule(), DraftLogRule(), SubmissionLogRule())
    PrincipalLogAuthorization(
        (valid,),
        StaticReplicaDirectory((valid,)),
        rules=rules,
    )
    invalid = PrincipalSession.create(
        "user",
        "A",
        "token",
        {"principal/user/draft/lesson/request/B": "append"},
    )
    try:
        PrincipalLogAuthorization(
            (invalid,),
            StaticReplicaDirectory((invalid,)),
            rules=rules,
        )
    except ValueError:
        pass
    else:
        raise AssertionError("another Replica received an append grant")


def branch_revisions_can_be_submitted(root: Path) -> None:
    class Tags:
        def __init__(self) -> None:
            self.calls = 0

        def create(self, **values: object) -> str:
            self.calls += 1
            assert values["source"] == "print('branch')"
            return "picopg/submissions/branch"

    store = FileReplicaLogStore(root)
    revision = append(store, record("principal/user/draft/lesson/revision/A", None, (), {
        "type": "draft.revised", "draftId": "lesson", "replicaId": "A",
        "source": "print('branch')", "base": None,
    }))
    request_log = "principal/user/submission/A/requests"
    invalid = append(store, record(request_log, None, (revision,), {
        "type": "submission.requested", "submissionId": "broken",
        "playgroundId": "lesson", "revision": "not-a-position",
    }))
    request = append(store, record(request_log, invalid, (revision,), {
        "type": "submission.requested", "submissionId": "one",
        "playgroundId": "lesson", "revision": revision.to_value(),
    }))
    tags = Tags()
    worker = SubmissionRequestConsumer(LogWriter(store), (request_log,), tags)
    assert worker.run_once() == 2
    assert worker.run_once() == 0
    assert tags.calls == 1
    results = store.read("principal/user/submission/A/results", None, 10).records
    assert results[0].data["type"] == "submission.failed"
    assert results[0].data["request"] == invalid.to_value()
    result = results[1]
    assert result.data["type"] == "submission.completed"
    assert result.data["request"] == request.to_value()
    assert result.requires == (request, revision)


class WorkersTest(unittest.TestCase):
    def test_draft_rejections_are_durable(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            draft_rejections_are_durable(Path(raw))

    def test_a_restart_does_not_replay_old_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            a_restart_does_not_replay_old_requests(Path(temporary))

    def test_draft_transitions_and_faults_are_visible(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            draft_transitions_and_faults_are_visible(Path(raw))

    def test_branch_revisions_can_be_submitted(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            branch_revisions_can_be_submitted(Path(raw))

    def test_replica_grants_are_fenced(self) -> None:
        replica_grants_are_fenced()

    def test_submission_results_follow_their_requests(self) -> None:
        self.assertEqual(
            submission_result_log("principal/user/submission/A/requests"),
            "principal/user/submission/A/results",
        )

    def test_missing_dependency_holds_cursor_across_restart_and_preserves_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = FileReplicaLogStore(root / "replica")
            principal_id, draft_id = "user", "lesson"
            rev_log = revision_log_id(principal_id, draft_id, "A")
            req_log = request_log_id(principal_id, draft_id, "A")
            r0 = append(store, record(rev_log, None, (), {
                "type": "draft.revised", "draftId": draft_id, "replicaId": "A", "source": "v0", "base": None,
            }))
            r1 = append(store, record(rev_log, r0, (), {
                "type": "draft.revised", "draftId": draft_id, "replicaId": "A", "source": "v1", "base": r0.to_value(),
            }))
            r2 = append(store, record(rev_log, r1, (), {
                "type": "draft.revised", "draftId": draft_id, "replicaId": "A", "source": "v2", "base": r1.to_value(),
            }))
            begin = append(store, record(req_log, None, (r0,), {
                "type": "draft.beginEditing", "commandId": "begin", "draftId": draft_id, "replicaId": "A",
                "expectedHead": r0.to_value(), "expectedEpoch": 0,
            }))
            adv1 = append(store, record(req_log, begin, (r0, r1), {
                "type": "draft.advance", "commandId": "adv-1", "draftId": draft_id, "replicaId": "A",
                "expectedHead": r0.to_value(), "expectedEpoch": 1, "targetHead": r1.to_value(),
            }))
            append(store, record(req_log, adv1, (r1, r2), {
                "type": "draft.advance", "commandId": "adv-2", "draftId": draft_id, "replicaId": "A",
                "expectedHead": r1.to_value(), "expectedEpoch": 1, "targetHead": r2.to_value(),
            }))

            hidden = {r1}

            class DelayedStore:
                def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
                    return getattr(store, name)

                def record(self, position: Position) -> ReplicatedRecord | None:
                    return None if position in hidden else store.record(position)

            checkpoint = root / "workers" / "drafts.json"
            delayed = DelayedStore()
            first_outcomes = DraftRequestConsumer(LogWriter(delayed), (req_log,), checkpoint=checkpoint).run_once()  # type: ignore[arg-type]
            # begin succeeds; adv-1 hits missingDependency and stops req_log so adv-2 does not run out-of-order.
            assert [result.kind for _, result in first_outcomes] == ["accepted", "missingDependency"]

            # Simulate server restart before r1 becomes visible, then r1 arrives.
            hidden.clear()
            restarted = DraftRequestConsumer(LogWriter(delayed), (req_log,), checkpoint=checkpoint)  # type: ignore[arg-type]
            second_outcomes = restarted.run_once()
            assert [result.kind for _, result in second_outcomes] == ["accepted", "accepted"]
            ref = second_outcomes[-1][1].ref
            assert ref is not None and ref.head == r2


if __name__ == "__main__":
    unittest.main()
