"""Content-addressed immutable blob storage (SHA-256) shared across packages, lessons, and evidence."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from uuid import uuid4

_SLUG_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_VERSION_ID = re.compile(r"sha256:([0-9a-f]{64})")


class PackageError(ValueError):
    pass


class PackageNotFound(FileNotFoundError):
    pass


class FilePackageStore:
    def __init__(self, root: Path) -> None:
        self._root = root

    def put(self, item_id: str, expected_version: str, payload: bytes) -> None:
        path = self._path(item_id, expected_version)
        if path.exists():
            if version_id(path.read_bytes()) != expected_version:
                raise PackageError(f"stored package is corrupt: {expected_version}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.parent / f".{uuid4().hex}.tmp"
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            _fsync_directory(path.parent)
        except OSError:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise

    def read(self, item_id: str, expected_version: str) -> bytes:
        path = self._path(item_id, expected_version)
        try:
            payload = path.read_bytes()
        except FileNotFoundError as error:
            raise PackageNotFound("package not found") from error
        if version_id(payload) != expected_version:
            raise PackageError(f"stored package is corrupt: {expected_version}")
        return payload

    def _path(self, item_id: str, expected_version: str) -> Path:
        validate_slug_id(item_id)
        digest = version_digest(expected_version)
        return self._root / item_id / digest


def validate_slug_id(value: object, label: str = "playground id") -> str:
    if not isinstance(value, str) or _SLUG_ID.fullmatch(value) is None:
        raise PackageError(f"{label} must be a lowercase slug")
    return value


def validate_playground_id(value: object) -> str:
    return validate_slug_id(value, "playground id")


def version_id(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def validate_version_id(value: object) -> str:
    if not isinstance(value, str):
        raise PackageError("version id is invalid")
    version_digest(value)
    return value


def version_digest(value: str) -> str:
    match = _VERSION_ID.fullmatch(value)
    if match is None:
        raise PackageError("version id must be sha256:<hex>")
    return match.group(1)


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        pass
