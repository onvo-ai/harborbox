"""The bubblewrap command line for one jail.

One jail is one command. It gets a fresh set of namespaces (user, mount, PID,
IPC, UTS, cgroup and, unless egress is wired in, network), the sandbox's own
system as a writable `/` (the template's image with the sandbox's changes on
top, see `harborbox.jail.overlay`), the sandbox's own folders as `/workspace`
and `/tmp`, and nothing else from the host.

The process inside is root in its own user namespace, so `apt-get install`,
`npm install -g` and `pip install` work and land in the sandbox's system. That
root is only a name: outside the jail it is the one unprivileged host account
that `setpriv` switched to before `bwrap` ran, and inside it holds no
capabilities at all. It cannot create user namespaces of its own and dies with
the `bwrap` that started it, so killing that one process -- or its cgroup --
ends everything the command started.

Kept as a pure function of a `JailSpec` so the flags can be read, reviewed and
tested without running anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

# Root inside the jail's own user namespace; see the module docstring.
SANDBOX_UID = 0
SANDBOX_GID = 0
WORKSPACE = "/workspace"
TMP = "/tmp"  # noqa: S108 - the path inside the jail, backed by the sandbox's own folder


@dataclass(frozen=True)
class JailSpec:
    """Everything one jail is made of.

    `extra_ro_binds` exists for tests, which have no unpacked image and borrow
    the host's `/usr` instead. The runtime never sets it.
    """

    root: Path
    workspace: Path
    tmp: Path
    argv: Sequence[str]
    env: Mapping[str, str]
    cwd: str = WORKSPACE
    uid: int = SANDBOX_UID
    gid: int = SANDBOX_GID
    hostname: str = "sandbox"
    share_network: bool = False
    extra_ro_binds: tuple[tuple[Path, str], ...] = field(default=())


def bwrap_argv(bwrap: str, spec: JailSpec) -> list[str]:
    """Return the full argv that runs `spec.argv` inside its jail."""
    if not spec.argv:
        message = "a jail needs a command to run"
        raise ValueError(message)
    argv = [
        bwrap,
        # Every namespace bubblewrap knows, then the user namespace again by
        # name: `--unshare-all` only *tries* it, and the jail is not one
        # without it.
        "--unshare-all",
        "--unshare-user",
    ]
    if spec.share_network:
        argv.append("--share-net")
    argv += [
        # A process inside cannot make a user namespace of its own, which is
        # what most container escapes start with.
        "--disable-userns",
        "--die-with-parent",
        # No controlling terminal to push keystrokes into (TIOCSTI).
        "--new-session",
        # Root by name only: no capability, even inside its own namespaces.
        "--cap-drop",
        "ALL",
        "--uid",
        str(spec.uid),
        "--gid",
        str(spec.gid),
        "--hostname",
        spec.hostname,
        # The sandbox's own system, writable: what a command installs stays.
        "--bind",
        str(spec.root),
        "/",
    ]
    for source, target in spec.extra_ro_binds:
        argv += ["--ro-bind", str(source), target]
    argv += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--bind",
        str(spec.workspace),
        WORKSPACE,
        "--bind",
        str(spec.tmp),
        TMP,
        "--chdir",
        spec.cwd,
        # The jail's environment is exactly what the caller and the image
        # gave it. Nothing of the Harborbox process -- its database URL, its
        # registry password -- leaks in by inheritance.
        "--clearenv",
    ]
    for key, value in spec.env.items():
        argv += ["--setenv", key, value]
    argv.append("--")
    argv += list(spec.argv)
    return argv
