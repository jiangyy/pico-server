from __future__ import annotations

import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from deploy.backup import create, restore


class BackupTest(unittest.TestCase):
    def test_backup(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            root = Path(raw_dir)
            data = root / "data"
            (data / "replica").mkdir(parents=True)
            (data / "auth").mkdir()
            (data / "packages").mkdir()
            (data / "replica" / "records.json").write_text("immutable facts", encoding="utf-8")
            (data / "auth" / "sessions.json").write_text("sessions", encoding="utf-8")
            (data / "packages" / "lesson.pico").write_bytes(b"package")
            backup = root / "backups" / "snapshot.tar.gz"
            create(data, backup)
            restored = root / "restored"
            restore(backup, restored)
            assert (restored / "replica" / "records.json").read_text(encoding="utf-8") == "immutable facts"
            assert (restored / "auth" / "sessions.json").read_text(encoding="utf-8") == "sessions"
            assert (restored / "packages" / "lesson.pico").read_bytes() == b"package"

            unsafe = root / "unsafe.tar.gz"
            payload = root / "payload"
            payload.write_text("bad", encoding="utf-8")
            with tarfile.open(unsafe, "w:gz") as archive:
                archive.add(payload, arcname="../outside")
            try:
                restore(unsafe, root / "unsafe-restore")
            except ValueError:
                pass
            else:
                raise AssertionError("unsafe archive was restored")


class InterruptedRestoreTest(unittest.TestCase):
    def test_a_restore_that_fails_halfway_leaves_no_copy_of_the_data_behind(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "data").mkdir()
            (root / "data" / "sessions.json").write_text("sessions", encoding="utf-8")
            create(root / "data", root / "backup.tar.gz")
            extract = tarfile.TarFile.extractall

            def disk_full(archive, path, **options):
                extract(archive, path, **options)
                raise OSError("disk is full")

            with mock.patch.object(tarfile.TarFile, "extractall", disk_full), self.assertRaises(OSError):
                restore(root / "backup.tar.gz", root / "restored")
            self.assertEqual(sorted(item.name for item in root.iterdir()), ["backup.tar.gz", "data"])


class UnrestorableBackupTest(unittest.TestCase):
    def test_a_link_in_the_data_directory_fails_the_backup_instead_of_the_restore(self) -> None:
        import os
        import tempfile
        from pathlib import Path
        from deploy.backup import create
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / "data"
            data.mkdir()
            (data / "file.txt").write_text("x", encoding="utf-8")
            os.symlink(data / "file.txt", data / "link")
            with self.assertRaisesRegex(ValueError, "link"):
                create(data, root / "backup.tar.gz")
            assert not (root / "backup.tar.gz").exists()


if __name__ == "__main__":
    unittest.main()
