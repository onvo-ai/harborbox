"""Per-sandbox resource ceilings in cgroup v2.

Each sandbox gets a folder under a cgroup subtree delegated to Harborbox
(`HARBORBOX_JAIL_CGROUP_ROOT`). That folder carries the sandbox's ceilings --
`memory.max` with swap off, `cpu.max`, `pids.max` -- and every command the
sandbox runs gets a child folder of its own beneath it, so concurrent
commands share one memory and CPU budget while each can still be stopped on
its own with `cgroup.kill`.

These are ceilings, not reservations: a sandbox with nothing running holds an
empty folder and costs nothing.

Everything here is file writes, so it is tested against a plain directory
that stands in for `/sys/fs/cgroup`.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

CPU_PERIOD_US = 100_000
CONTROLLERS = ("memory", "cpu", "pids")


@dataclass(frozen=True)
class CgroupLimits:
    memory_mb: int
    cpu: float
    pids: int


class CgroupError(RuntimeError):
    """The delegated subtree cannot hold sandboxes."""


def prepare_root(root: Path) -> None:
    """Make `root` able to hand its children memory, CPU and process limits.

    cgroup v2 lets a folder pass controllers down only if it holds no
    processes itself, so the Harborbox process must not live in `root`:
    deploy it in a sibling (see `compose.jail.yaml`).
    """
    if not (root / "cgroup.controllers").exists():
        message = (
            f"{root} is not a cgroup v2 folder; HARBORBOX_JAIL_CGROUP_ROOT must "
            f"name a folder under a cgroup2 mount that this process may write"
        )
        raise CgroupError(message)
    available = set((root / "cgroup.controllers").read_text().split())
    missing = [name for name in CONTROLLERS if name not in available]
    if missing:
        message = (
            f"{root} does not offer the {', '.join(missing)} controller(s); "
            f"delegate them from the parent's cgroup.subtree_control"
        )
        raise CgroupError(message)
    try:
        (root / "cgroup.subtree_control").write_text(" ".join(f"+{name}" for name in CONTROLLERS))
    except OSError as exc:
        message = (
            f"could not enable controllers below {root} ({exc}); it must hold "
            f"no processes of its own"
        )
        raise CgroupError(message) from exc


class SandboxCgroup:
    """One sandbox's folder, and the per-command folders below it."""

    def __init__(self, root: Path, name: str) -> None:
        self.path = root / name

    def create(self, limits: CgroupLimits) -> None:
        self.path.mkdir(exist_ok=True)
        (self.path / "memory.max").write_text(str(limits.memory_mb * 1024 * 1024))
        # Swap would let a sandbox go over its ceiling by paging, slowly,
        # instead of being stopped at it.
        swap = self.path / "memory.swap.max"
        if swap.exists():
            swap.write_text("0")
        quota = max(1000, round(limits.cpu * CPU_PERIOD_US))
        (self.path / "cpu.max").write_text(f"{quota} {CPU_PERIOD_US}")
        (self.path / "pids.max").write_text(str(limits.pids))

    def command(self, name: str) -> Path:
        """Make the folder one command runs in, and return it."""
        path = self.path / name
        path.mkdir()
        return path

    def oom_kills(self) -> int:
        """How many times the kernel has killed something here for memory."""
        try:
            text = (self.path / "memory.events").read_text()
        except OSError:
            return 0
        for line in text.splitlines():
            key, _, value = line.partition(" ")
            if key == "oom_kill":
                return int(value)
        return 0

    @staticmethod
    def kill(path: Path) -> None:
        """Kill every process in `path` and below, then remove the folder.

        `cgroup.kill` (Linux 5.14+) kills the whole subtree atomically, with
        no pid read back and signalled later -- which could by then be some
        other process's.
        """
        with contextlib.suppress(OSError):
            (path / "cgroup.kill").write_text("1")
        _remove_tree(path)

    def destroy(self) -> None:
        if self.path.exists():
            self.kill(self.path)


def launcher(procs: Path) -> list[str]:
    """Return an argv prefix that joins `procs`' cgroup, then execs the rest.

    The process writes its own pid into the cgroup before it becomes `bwrap`,
    so nothing the command starts ever runs outside its limits.
    """
    return ["/bin/sh", "-c", 'echo $$ > "$0" && exec "$@"', str(procs / "cgroup.procs")]


def _remove_tree(path: Path) -> None:
    """Remove a cgroup folder and its children, deepest first.

    A cgroup folder is removed with `rmdir` even though it shows files: the
    files are the kernel's. A folder that still holds a dying process refuses,
    and is left for the next sweep rather than failing the caller.
    """
    if not path.exists():
        return
    for child in sorted(
        (entry for entry in path.rglob("*") if entry.is_dir()),
        key=lambda entry: len(entry.parts),
        reverse=True,
    ):
        _rmdir(child)
    _rmdir(path)


def _rmdir(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        # Under a real cgroup2 mount the kernel's files go with the folder,
        # and an `rmdir` that fails means a process is still dying in it;
        # the unlinks below then fail too, harmlessly. In the tests'
        # stand-in the files are plain files, and this clears them.
        for entry in path.iterdir():
            if entry.is_file():
                with contextlib.suppress(OSError):
                    entry.unlink()
        with contextlib.suppress(OSError):
            path.rmdir()
