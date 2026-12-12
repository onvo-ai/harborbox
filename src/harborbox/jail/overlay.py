"""Each sandbox's own system: the template's image with the sandbox's changes on top.

A sandbox's `/` is an overlayfs mount. The lower layer is the template's
unpacked image, shared read-only by every sandbox made from it; the upper
layer is the sandbox's own `system/upper` folder, which receives everything a
command changes outside `/workspace` and `/tmp`: `apt-get install`, global
npm and pip installs, `/usr/local`, `/etc`. So installs last across commands,
pauses and Harborbox restarts, and each sandbox only costs the disk of what it
changed.

Harborbox mounts the overlay itself, on the host, as root. Two reasons:

- `redirect_dir=on`, without which overlayfs refuses to rename a folder that
  came from the image (EXDEV). dpkg renames folders on every install, so
  without it `apt-get install` fails. The kernel only allows the option on a
  mount made outside a user namespace.
- The jail then binds the finished mount, so any `bwrap` works; bubblewrap's
  own overlay options need 0.11, newer than Debian 12 or Ubuntu 24.04 ship.

A sandbox keeps the image it started with. Overlayfs does not support
changing a lower layer under an existing upper one, so a new template image
reaches a sandbox only through a new sandbox (see docs/jail-runtime.md).
"""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

# Characters the kernel's overlay option parser treats as syntax.
_UNSAFE = frozenset(",:\\=\n")


class OverlayError(RuntimeError):
    """A sandbox's system could not be mounted or unmounted."""


class Mounter(Protocol):
    def is_mounted(self, target: Path) -> bool: ...

    def mount(self, *, lower: Path, upper: Path, work: Path, target: Path) -> None: ...

    def unmount(self, target: Path) -> None: ...


def overlay_options(*, lower: Path, upper: Path, work: Path) -> str:
    """Return the `-o` value for one sandbox's overlay mount."""
    for path in (lower, upper, work):
        text = str(path)
        if not path.is_absolute() or _UNSAFE.intersection(text):
            message = f"{text!r} cannot be used in an overlay mount"
            raise OverlayError(message)
    return f"lowerdir={lower},upperdir={upper},workdir={work},redirect_dir=on"


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 - argv built from settings and checked paths
        list(argv), capture_output=True, timeout=60, check=False
    )


class OverlayMounter:
    """Mounts with the host's `mount` and `umount`; needs root."""

    def __init__(
        self,
        *,
        mount: str = "mount",
        umount: str = "umount",
        run: Callable[[Sequence[str]], subprocess.CompletedProcess[bytes]] = _run,
    ) -> None:
        self._mount = mount
        self._umount = umount
        self._run = run

    def is_mounted(self, target: Path) -> bool:
        return os.path.ismount(target)

    def mount(self, *, lower: Path, upper: Path, work: Path, target: Path) -> None:
        if self.is_mounted(target):
            return
        options = overlay_options(lower=lower, upper=upper, work=work)
        result = self._run([self._mount, "-t", "overlay", "overlay", "-o", options, str(target)])
        if result.returncode != 0:
            message = f"could not mount the sandbox's system: {_said(result)}"
            raise OverlayError(message)

    def unmount(self, target: Path) -> None:
        if not self.is_mounted(target):
            return
        result = self._run([self._umount, str(target)])
        if result.returncode != 0:
            # Busy (a command still holds it): detach it now, and the kernel
            # finishes once the last user lets go.
            result = self._run([self._umount, "--lazy", str(target)])
        if result.returncode != 0 or self.is_mounted(target):
            message = f"could not unmount the sandbox's system: {_said(result)}"
            raise OverlayError(message)


def _said(result: subprocess.CompletedProcess[bytes]) -> str:
    text = (result.stderr or result.stdout or b"").decode("utf-8", errors="replace").strip()
    return text or f"exit code {result.returncode}"
