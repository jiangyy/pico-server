"""Private, immutable snapshots of explicitly collected lesson work."""

import json
from pathlib import Path

from picopg.server.platform.validation import utc_now
from picopg.server.domains.live.runs import LessonError, LessonRun
from picopg.server.platform.persistence.packages import FilePackageStore, version_id


class Collections:
    def __init__(self, root: Path):
        self.index = root / "batches"
        self.batches = FilePackageStore(self.index)
        self.snapshots = FilePackageStore(root / "snapshots")

    def _save(self, store: FilePackageStore, run: LessonRun, value: dict) -> str:
        payload = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        digest = version_id(payload)
        store.put(run.run_id, digest, payload)
        return digest

    def save(self, run: LessonRun, teacher: str, capture: dict) -> dict:
        if not run.lesson:
            raise LessonError("shared lesson required")
        entries = []
        for result in capture["results"]:
            entry = {**result["seat"], "received": result["received"], "seq": result["seq"],
                     "states": result["states"], "version": result["version"],
                     "snapshot": self._save(self.snapshots, run, result["scopes"]),
                     "background": self._save(self.snapshots, run, result["background"])}
            entries.append(entry)
        if not entries:
            return {"missing": capture["missing"], "entries": []}
        batch = {"runId": run.run_id, **run.lesson.value(), "collectedBy": teacher, "at": utc_now(),
                 "slide": capture["slide"], "entries": entries, "missing": capture["missing"]}
        return {**batch, "id": self._save(self.batches, run, batch)}

    def has_work(self, run: LessonRun) -> bool:
        return any((self.index / run.run_id).glob("[0-9a-f]*"))

    def list(self, run: LessonRun) -> list[dict]:
        directory = self.index / run.run_id
        batches = []
        for path in directory.glob("[0-9a-f]*"):
            if len(path.name) == 64:
                digest = "sha256:" + path.name
                batches.append({**json.loads(self.batches.read(run.run_id, digest)), "id": digest})
        return sorted(batches, key=lambda batch: batch["at"], reverse=True)

    def read(self, run: LessonRun, batch_id: str, index: int) -> dict:
        batch = json.loads(self.batches.read(run.run_id, batch_id))
        if not 0 <= index < len(batch["entries"]):
            raise LessonError("unknown work")
        entry = batch["entries"][index]
        # Earlier batches kept one teacher picture for all their entries; they are never rewritten.
        background = entry["background"] if "background" in entry else batch["background"]
        return {"teacher": json.loads(self.snapshots.read(run.run_id, background)),
                "scopes": json.loads(self.snapshots.read(run.run_id, entry["snapshot"]))}
