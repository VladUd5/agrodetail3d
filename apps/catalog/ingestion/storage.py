"""Private quarantine for opaque, content-addressed files. Linux only."""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from .http import IngestionError, verify_asset

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_WRITE_FLAGS = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_MAX_ASSET_BYTES = 10 * 1024 * 1024


def _storage_error() -> IngestionError:
    return IngestionError("storage_unavailable", "Приватный карантин недоступен или небезопасен.")


def _verify_private(fd: int, mode: int) -> None:
    metadata = os.fstat(fd)
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != mode:
        raise _storage_error()


@contextmanager
def _directory(parent: int, name: str) -> Iterator[int]:
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent)
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        _verify_private(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_root(root: Path) -> Iterator[int]:
    # Open from "/" using relative descriptors, not a stat/open sequence on paths.
    if len(root.parts) < 2:
        raise _storage_error()
    fd = os.open(root.anchor, _DIR_FLAGS)
    try:
        for name in root.parts[1:]:
            try:
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                with suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        _verify_private(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def _existing_blob(directory: int, filename: str, data: bytes) -> bool:
    try:
        fd = os.open(filename, _READ_FLAGS, dir_fd=directory)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as blob:
        _verify_private(fd, 0o600)
        metadata = os.fstat(fd)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size != len(data)
            or blob.read(len(data) + 1) != data
        ):
            raise IngestionError("storage_mismatch", "Целостность файла в карантине нарушена.")
    return True


def _write_blob(directory: int, filename: str, data: bytes) -> None:
    temporary = f".{uuid4().hex}.tmp"
    fd = os.open(temporary, _WRITE_FLAGS, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w+b") as blob:
            _verify_private(fd, 0o600)
            blob.write(data)
            blob.flush()
            blob.seek(0)
            if blob.read(len(data) + 1) != data:
                raise IngestionError("storage_mismatch", "Не удалось проверить запись файла.")
            os.fsync(fd)
        os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


class QuarantineStorage:
    def __init__(
        self,
        root: str | Path,
        *,
        public_roots: Iterable[str | Path] = (),
    ) -> None:
        self._root = Path(os.path.abspath(root))
        self._public_roots = tuple(Path(os.path.abspath(path)) for path in public_roots if path)

    def store(self, data: bytes, mime: str) -> tuple[str, str, bool]:
        if len(data) > _MAX_ASSET_BYTES:
            raise IngestionError("byte_limit", "Превышен размер файла.")
        suffix = verify_asset(data, mime)
        digest = hashlib.sha256(data).hexdigest()
        shard, filename = digest[:2], f"{digest}.{suffix}"
        try:
            for public in self._public_roots:
                for location in {public, public.resolve()}:
                    if self._root.is_relative_to(location) or location.is_relative_to(self._root):
                        raise _storage_error()
            with (
                _open_root(self._root) as root,
                _directory(root, "sha256") as blobs,
                _directory(blobs, shard) as directory,
            ):
                # A directory lock serializes same-shard writers, including other processes.
                fcntl.flock(directory, fcntl.LOCK_EX)
                reused = _existing_blob(directory, filename, data)
                if not reused:
                    _write_blob(directory, filename, data)
        except (OSError, RuntimeError, ValueError):
            raise _storage_error() from None
        return digest, f"sha256/{shard}/{filename}", reused
