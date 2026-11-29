"""Descriptor-relative writes beneath a trusted directory, without following links."""

from __future__ import annotations

import contextlib
import os
import secrets
import stat
from pathlib import Path
from typing import Iterator, TextIO


@contextlib.contextmanager
def _parent(root: Path, path: Path, *, create: bool = True) -> Iterator[tuple[int, str]]:
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    try:
        parts = path.relative_to(root).parts
    except ValueError as exc:
        raise OSError(f"write outside trusted root: {path}") from exc
    if not parts:
        raise OSError(f"write target is a directory: {path}")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _existing(fd: int, name: str) -> tuple[int, bool, bool]:
    try:
        src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return 0o666, False, False
    try:
        info = os.fstat(src)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"unsafe write target: {name}")
        return stat.S_IMODE(info.st_mode), b"\r\n" in os.read(src, 65536), True
    finally:
        os.close(src)


def read_file(root: Path, path: Path) -> bytes:
    """Read a regular, single-link file without following symlinks beneath root."""
    with _parent(root, path, create=False) as (parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError(f"unsafe read target: {path}")
            return stream.read()


def atomic_write(root: Path, path: Path, text: str | bytes) -> None:
    """Replace a regular file under root without traversing symlinks."""
    with _parent(root, path) as (parent, name):
        mode, crlf, exists = _existing(parent, name)
        if isinstance(text, str):
            if crlf and "\r\n" not in text:
                text = text.replace("\n", "\r\n")
            text = text.encode("utf-8")
        temp = f".{name}.{secrets.token_hex(12)}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                if exists:
                    os.fchmod(stream.fileno(), mode)
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=parent)


def open_append(root: Path, path: Path) -> TextIO:
    with _parent(root, path) as (parent, name):
        fd = os.open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666, dir_fd=parent)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            raise OSError(f"unsafe write target: {path}")
        return os.fdopen(fd, "a", encoding="utf-8")


def append_text(root: Path, path: Path, text: str) -> None:
    """Append to a regular single-link file beneath root without following links."""
    with open_append(root, path) as stream:
        stream.write(text)


def ensure_directory(root: Path, path: Path) -> None:
    with _parent(root, path) as (parent, name):
        try:
            os.mkdir(name, 0o755, dir_fd=parent)
        except FileExistsError:
            pass
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        os.close(fd)


def unlink(root: Path, path: Path) -> None:
    with _parent(root, path) as (parent, name):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=parent)


def reserve(root: Path, path: Path) -> None:
    with _parent(root, path) as (parent, name):
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=parent)
        os.close(fd)


def replace(root: Path, source: Path, target: Path) -> None:
    with _parent(root, source) as (src, src_name), _parent(root, target) as (dst, dst_name):
        os.replace(src_name, dst_name, src_dir_fd=src, dst_dir_fd=dst)
