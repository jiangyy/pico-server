"""Playground ZIP archive validation and manifest inspection."""

from __future__ import annotations

import json
import stat
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath
from typing import Protocol

from picopg.server.platform.persistence.packages import (
    FilePackageStore,
    PackageError,
    PackageNotFound,
    validate_playground_id,
    validate_version_id,
    version_digest,
    version_id,
)

__all__ = [
    "FilePackageStore",
    "MAX_ARCHIVE_BYTES",
    "MAX_COMPRESSION_RATIO",
    "MAX_ENTRIES",
    "MAX_FILE_BYTES",
    "MAX_UNCOMPRESSED_BYTES",
    "PackageAdapter",
    "PackageError",
    "PackageInfo",
    "PackageNotFound",
    "ZIP_MEDIA_TYPE",
    "ZipPackageAdapter",
    "validate_playground_id",
    "validate_version_id",
    "version_digest",
    "version_id",
]

ZIP_MEDIA_TYPE = "application/zip"
MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_ENTRIES = 1024
MAX_COMPRESSION_RATIO = 200


@dataclass(frozen=True, slots=True)
class PackageInfo:
    media_type: str
    title: str | None
    requires_submission: bool = False


class PackageAdapter(Protocol):
    media_type: str
    max_bytes: int

    def inspect(self, payload: bytes) -> PackageInfo: ...


class ZipPackageAdapter:
    media_type = ZIP_MEDIA_TYPE
    max_bytes = MAX_ARCHIVE_BYTES

    def inspect(self, payload: bytes) -> PackageInfo:
        if len(payload) > MAX_ARCHIVE_BYTES:
            raise PackageError("package is larger than 10 MiB")
        try:
            archive = zipfile.ZipFile(BytesIO(payload))
        except (OSError, zipfile.BadZipFile) as error:
            raise PackageError("package is not a valid ZIP archive") from error

        manifest_bytes: bytes | None = None
        seen: set[str] = set()
        folded: set[str] = set()
        total = 0
        try:
            entries = archive.infolist()
            if len(entries) > MAX_ENTRIES:
                raise PackageError("package has too many entries")
            for entry in entries:
                name = _package_path(entry.filename)
                if name in seen or name.casefold() in folded:
                    raise PackageError(f"duplicate package path: {name}")
                seen.add(name)
                folded.add(name.casefold())
                if entry.flag_bits & 0x1:
                    raise PackageError(f"encrypted package entry: {name}")
                if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise PackageError(f"unsupported compression for {name}")
                mode = (entry.external_attr >> 16) & 0o170000
                if entry.is_dir() or mode == stat.S_IFDIR:
                    raise PackageError(f"directory entry is not allowed: {name}")
                if mode not in (0, stat.S_IFREG):
                    raise PackageError(f"non-regular package entry: {name}")
                if entry.file_size > MAX_FILE_BYTES:
                    raise PackageError(f"package entry is too large: {name}")
                total += entry.file_size
                if total > MAX_UNCOMPRESSED_BYTES:
                    raise PackageError("package expands beyond 8 MiB")
                if (
                    entry.file_size >= 4096
                    and entry.file_size > max(entry.compress_size, 1) * MAX_COMPRESSION_RATIO
                ):
                    raise PackageError(f"suspicious compression ratio: {name}")
                # 只解到声明的大小为止：谎报大小的压缩炸弹不会先整个展开在内存里。
                with archive.open(entry) as source:
                    content = source.read(entry.file_size + 1)
                if len(content) != entry.file_size:
                    raise PackageError(f"package entry size changed: {name}")
                if name == "picopg.json":
                    manifest_bytes = content
        except (EOFError, OSError, RuntimeError, zipfile.BadZipFile, zlib.error) as error:
            raise PackageError("package contains an unreadable entry") from error
        finally:
            archive.close()

        if manifest_bytes is None:
            raise PackageError("package is missing picopg.json")
        if "course/index.html" not in seen:
            raise PackageError("package is missing course/index.html")
        title, requires_submission = _manifest(manifest_bytes, seen)
        return PackageInfo(ZIP_MEDIA_TYPE, title, requires_submission)


def _package_path(raw: str) -> str:
    if not raw or "\\" in raw or "\x00" in raw:
        raise PackageError("package path is invalid")
    normalized = unicodedata.normalize("NFC", raw)
    if normalized != raw or any(ord(character) < 32 for character in raw):
        raise PackageError(f"package path is not portable: {raw!r}")
    path = PurePosixPath(raw)
    if path.is_absolute() or str(path) != raw or any(part in ("", ".", "..") for part in path.parts):
        raise PackageError(f"unsafe package path: {raw!r}")
    name = str(path)
    if name == "picopg.json" or name.startswith("course/") or name.startswith("starter/"):
        return name
    raise PackageError(f"unexpected package path: {name}")


def _manifest(payload: bytes, paths: set[str]) -> tuple[str | None, bool]:
    """picopg.json 里的标题，与这门课要不要交作业（课程在自己的 skill.json 里声明，发布时写进来）。"""
    try:
        value = json.loads(payload.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PackageError("picopg.json is invalid JSON") from error
    if not isinstance(value, dict):
        raise PackageError("picopg.json must be an object")
    if value.get("schemaVersion") != 1:
        raise PackageError("picopg.json schemaVersion must be 1")
    if value.get("runtime") != "python":
        raise PackageError("picopg.json runtime must be python")
    module = value.get("module")
    if not isinstance(module, str) or not module.endswith(".js"):
        raise PackageError("picopg.json module must be a JavaScript package path")
    module = _package_path(module)
    if not module.startswith("course/") or module not in paths:
        raise PackageError("picopg.json module is missing from the package")
    title = value.get("title")
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise PackageError("picopg.json title must be a non-empty string")
    requires_submission = value.get("requiresSubmission", False)
    if not isinstance(requires_submission, bool):
        raise PackageError("picopg.json requiresSubmission must be a boolean")
    return title, requires_submission
