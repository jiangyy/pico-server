from __future__ import annotations

import io
import json
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

from deploy.smoke import prepare, verify
from picopg.server.bootstrap.app import build_server
from picopg.server.domains.auth.model import PrincipalAccount
from picopg.server.domains.submissions.git_tags import GitSubmissionTagWriter


def _package() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("picopg.json", json.dumps({
            "schemaVersion": 1,
            "runtime": "python",
            "module": "course/smoke.js",
            "title": "Deployment smoke",
        }))
        archive.writestr("course/index.html", "smoke")
        archive.writestr("course/smoke.js", "export const Root = () => null;")
        archive.writestr("starter/main.py", "print('starter')\n")
    return output.getvalue()


def _git(repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=True,
        capture_output=True,
        text=True,
    )


def _repository(path: Path) -> None:
    path.mkdir()
    _git(path, "init", "-q")
    (path / "README.md").write_text("smoke\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(
        path,
        "-c",
        "user.name=PicoPG Test",
        "-c",
        "user.email=test@picopg.invalid",
        "commit",
        "-q",
        "-m",
        "Initialize smoke repository",
    )


def _start(data: Path, repository: Path):
    server = build_server(
        data,
        host="127.0.0.1",
        port=0,
        token="operator-token",
        principal_accounts=[PrincipalAccount.create(
            "student", "access-code", ("playgrounds", "drafts", "submissions", "analysis")
        )],
        secure_cookies=False,
        submission_tag_writer=GitSubmissionTagWriter({"smoke": repository}),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, thread, f"http://{host}:{port}"


def _stop(server, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


class SmokeTest(unittest.TestCase):
    def test_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            root = Path(raw_dir)
            data = root / "data"
            repository = root / "submission-repository"
            _repository(repository)

            server, thread, base_url = _start(data, repository)
            try:
                published = server.services.playgrounds.publish(
                    "smoke", None, "application/zip", _package()
                )
                assert published.status == "accepted"
                state, prepared = prepare(
                    base_url,
                    "access-code",
                    "operator-token",
                    "smoke",
                    allow_http=True,
                    check_static=False,
                )
                assert prepared.principal_id == "student"
                assert prepared.tag == state.tag
                _git(repository, "rev-parse", "--verify", f"refs/tags/{state.tag}")
                first_replica = state.replica_id
                state, prepared = prepare(
                    base_url,
                    "access-code",
                    "operator-token",
                    "smoke",
                    allow_http=True,
                    check_static=False,
                )
                assert state.replica_id != first_replica
                assert prepared.tag == state.tag
                _git(repository, "rev-parse", "--verify", f"refs/tags/{state.tag}")
            finally:
                _stop(server, thread)

            server, thread, base_url = _start(data, repository)
            try:
                verified = verify(
                    base_url,
                    "operator-token",
                    state,
                    allow_http=True,
                    check_static=False,
                )
                assert verified.principal_id == "student"
                assert verified.replica_id == state.replica_id
                assert verified.tag == state.tag
                assert verified.submissions >= 1
            finally:
                _stop(server, thread)


if __name__ == "__main__":
    unittest.main()
