"""Course packages come from outside: a hostile or broken archive is refused, never unpacked past its limits."""

from __future__ import annotations

import io
import json
import stat
import struct
import tracemalloc
import unittest
import zipfile

from picopg.server.domains.content.packages import MAX_FILE_BYTES, PackageError, ZipPackageAdapter


def package(*extra: tuple[str | zipfile.ZipInfo, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("picopg.json", json.dumps({"schemaVersion": 1, "runtime": "python", "module": "course/demo.js"}))
        archive.writestr("course/index.html", "course")
        archive.writestr("course/demo.js", "export const Root = () => null;")
        for name, content in extra:
            archive.writestr(name, content, zipfile.ZIP_DEFLATED)
    return output.getvalue()


class ZipPackageTest(unittest.TestCase):
    def test_unsafe_paths_links_and_oversized_files_are_refused(self) -> None:
        link = zipfile.ZipInfo("course/link")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        ZipPackageAdapter().inspect(package(("course/data.txt", b"fine")))
        for name, content in (
            ("../outside", b"x"), ("/etc/passwd", b"x"), ("course/../../x", b"x"), ("course\\x", b"x"),
            ("other/x", b"x"), ("course/INDEX.html", b"x"), ("course/dir/", b""), (link, b"/etc/passwd"),
            ("course/big.bin", b"\0" * (MAX_FILE_BYTES + 1)), ("course/zeros.bin", b"\0" * MAX_FILE_BYTES),
        ):
            with self.subTest(name=name), self.assertRaises(PackageError):
                ZipPackageAdapter().inspect(package((name, content)))

    def test_a_bomb_that_lies_about_its_size_is_not_expanded(self) -> None:
        size = 64 * 1024 * 1024
        payload = bytearray(package(("course/bomb.bin", b"\0" * size)))
        entry = payload.rfind(b"PK\x01\x02")
        self.assertEqual(struct.unpack_from("<I", payload, entry + 24)[0], size)
        struct.pack_into("<I", payload, entry + 24, 1000)
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        with self.assertRaises(PackageError):
            ZipPackageAdapter().inspect(bytes(payload))
        self.assertLess(tracemalloc.get_traced_memory()[1], 8 * 1024 * 1024)

    def test_damaged_compressed_data_is_a_bad_package(self) -> None:
        payload = bytearray(package(("course/data.txt", bytes(range(256)) * 20)))
        start = payload.find(b"course/data.txt") + len("course/data.txt")
        payload[start:start + 40] = b"\xff" * 40
        with self.assertRaises(PackageError):
            ZipPackageAdapter().inspect(bytes(payload))


if __name__ == "__main__":
    unittest.main()
