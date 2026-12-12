"""File operations on a sandbox's own folders, done from the host.

Under OpenSandbox a file call went to a daemon inside the container. Here
there is nothing running inside a sandbox between commands, so Harborbox
reads and writes the sandbox's folders itself -- which means it is the host
process walking a tree the sandbox controls. A sandbox can leave a symlink
anywhere in that tree, pointing at the host's `/etc` or at another sandbox,
so every path is walked one component at a time with `O_NOFOLLOW` from a
file descriptor for the sandbox's own folder: a symlink anywhere on the way
is refused, never followed.

Only `/workspace` and `/tmp` are reachable. Everything else in a jail is the
sandbox's own system (the template's image plus what its commands installed),
which nothing should need to reach through this API.

What this API creates is handed to the account the jails run as, so a command
-- root inside its jail, that account outside -- can change or delete it.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class JailPathError(ValueError):
    """A path the file API will not touch: outside the folders, or a symlink."""


@dataclass(frozen=True)
class Entry:
    name: str
    path: str
    is_dir: bool
    size: int


class SandboxFiles:
    """The sandbox-visible paths `/workspace/...` and `/tmp/...`, on the host."""

    def __init__(
        self,
        roots: dict[str, Path],
        *,
        default: str,
        owner: tuple[int, int] | None = None,
    ) -> None:
        self.roots = roots
        self.default = default
        self.owner = owner

    def _split(self, path: str) -> tuple[str, Path, tuple[str, ...]]:
        pure = PurePosixPath(path)
        if not pure.is_absolute():
            pure = PurePosixPath(self.default) / pure
        parts: list[str] = []
        for part in pure.parts[1:]:
            if part in {"", "."}:
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(part)
        if not parts:
            message = f"{path} is outside /workspace and /tmp"
            raise JailPathError(message)
        mount = "/" + parts[0]
        root = self.roots.get(mount)
        if root is None:
            message = (
                f"{path} is outside /workspace and /tmp, the only folders the "
                f"file API reaches under the jail runtime"
            )
            raise JailPathError(message)
        return mount, root, tuple(parts[1:])

    @contextlib.contextmanager
    def _folder(self, root: Path, parts: tuple[str, ...], *, create: bool = False) -> Iterator[int]:
        """Yield a descriptor for `root/parts...`, never through a symlink."""
        fd = os.open(root, _DIR_FLAGS)
        try:
            for part in parts:
                try:
                    child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(part, 0o755, dir_fd=fd)
                    child = os.open(part, _DIR_FLAGS, dir_fd=fd)
                    self._give(child)
                except OSError as exc:
                    _refuse_links(exc, part)
                    raise
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    def _give(self, fd: int) -> None:
        if self.owner is not None:
            os.fchown(fd, *self.owner)

    def make_folder(self, path: str) -> None:
        """Make `path` and its parents, as `mkdir -p` would, inside the root."""
        _, root, parts = self._split(path)
        with self._folder(root, parts, create=True):
            pass

    def read(self, path: str) -> bytes:
        _, root, parts = self._split(path)
        if not parts:
            raise IsADirectoryError(path)
        with self._folder(root, parts[:-1]) as folder:
            try:
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder)
            except OSError as exc:
                _refuse_links(exc, path)
                raise
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    message = f"{path} is not a regular file"
                    raise JailPathError(message)
                return handle.read()

    def open_for_write(self, path: str) -> int:
        """Return a descriptor for `path`, truncated, making its folders."""
        _, root, parts = self._split(path)
        if not parts:
            message = f"{path} is a folder"
            raise JailPathError(message)
        with self._folder(root, parts[:-1], create=True) as folder:
            try:
                fd = os.open(
                    parts[-1],
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o644,
                    dir_fd=folder,
                )
            except OSError as exc:
                _refuse_links(exc, path)
                raise
            self._give(fd)
            return fd

    def write(self, path: str, content: bytes) -> None:
        fd = self.open_for_write(path)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)

    def list(self, path: str) -> list[Entry]:
        mount, root, parts = self._split(path)
        base = "/".join((mount, *parts))
        with self._folder(root, parts) as folder:
            entries: list[Entry] = []
            for name in sorted(os.listdir(folder)):  # noqa: PTH208 - a descriptor, not a path
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                is_dir = stat.S_ISDIR(info.st_mode)
                entries.append(
                    Entry(
                        name=name,
                        path=f"{base}/{name}",
                        is_dir=is_dir,
                        size=0 if is_dir else info.st_size,
                    )
                )
            return entries

    def remove(self, path: str) -> None:
        _, root, parts = self._split(path)
        if not parts:
            message = f"{path} is a mount point and cannot be removed"
            raise JailPathError(message)
        with self._folder(root, parts[:-1]) as folder:
            info = os.stat(parts[-1], dir_fd=folder, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                # `rmtree` with a `dir_fd` walks by descriptor and does not
                # follow symlinks inside the tree it removes.
                shutil.rmtree(parts[-1], dir_fd=folder)
            else:
                os.unlink(parts[-1], dir_fd=folder)


def _refuse_links(exc: OSError, path: str) -> None:
    # O_NOFOLLOW on a symlink fails with ELOOP; O_DIRECTORY on a symlink to a
    # folder fails with ENOTDIR. Either way the path went through a link.
    if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
        message = f"{path} goes through a symlink or a file, which the file API does not follow"
        raise JailPathError(message) from exc
