"""Each sandbox's own network namespace: loopback, and the egress proxy on it.

The namespace is made once per sandbox and kept, like its files, by
bind-mounting it onto `<sandbox>/netns`. Commands join it (`nsenter
--net=...`) before switching to the jail account, and bubblewrap then keeps it
(`--share-net`) instead of making an empty one. So all of a sandbox's commands
share one loopback, as processes in one container do, and no two sandboxes
share anything.

Nothing in the namespace leads out: no interface but `lo`, no route. The only
way out is a listening socket Harborbox opens on 127.0.0.1 inside it, which
belongs to Harborbox's egress proxy (`harborbox.jail.egress`). A socket stays
in the namespace it was made in, whichever thread later accepts on it, so the
proxy serves every sandbox from Harborbox's own event loop.

Entering a namespace changes only the calling thread, so each entry happens in
a thread of its own that ends afterwards, never in a pooled worker. Needs
root.
"""

from __future__ import annotations

import fcntl
import os
import socket
import struct
import subprocess
import threading
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_SIOCGIFFLAGS = 0x8913
_SIOCSIFFLAGS = 0x8914
_IFF_UP = 0x1


class NetnsError(RuntimeError):
    """A sandbox's network namespace could not be made, entered or removed."""


class Networks(Protocol):
    def listen(self, path: Path, port: int) -> socket.socket: ...

    def remove(self, path: Path) -> None: ...


def _in_thread[T](work: Callable[[], T]) -> T:
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["value"] = work()
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller
            outcome["error"] = exc

    thread = threading.Thread(target=run, name="harborbox-netns", daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]  # type: ignore[misc]
    return outcome["value"]  # type: ignore[return-value]


def _loopback_up() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        request = struct.pack("16sH", b"lo", 0)
        flags = struct.unpack("16sH", fcntl.ioctl(probe, _SIOCGIFFLAGS, request))[1]
        fcntl.ioctl(probe, _SIOCSIFFLAGS, struct.pack("16sH", b"lo", flags | _IFF_UP))


def _listener(port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(128)
        listener.setblocking(False)  # noqa: FBT003 - socket API
    except OSError:
        listener.close()
        raise
    return listener


def _run(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, capture_output=True, timeout=60, check=False)  # noqa: S603


class NamespaceNetworks:
    """Makes, re-enters and removes sandbox namespaces with the host's `mount`."""

    def __init__(
        self,
        *,
        mount: str = "mount",
        umount: str = "umount",
        run: Callable[[list[str]], subprocess.CompletedProcess[bytes]] = _run,
    ) -> None:
        self._mount = mount
        self._umount = umount
        self._run = run

    def listen(self, path: Path, port: int) -> socket.socket:
        """Return a listener on 127.0.0.1:`port` in the namespace kept at `path`.

        Makes the namespace first if `path` holds none (a new sandbox, or the
        host rebooted); enters the kept one otherwise (Harborbox restarted).
        """
        if os.path.ismount(path):
            return _in_thread(lambda: self._enter(path, port))
        return _in_thread(lambda: self._create(path, port))

    def _enter(self, path: Path, port: int) -> socket.socket:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            os.setns(fd, os.CLONE_NEWNET)
        finally:
            os.close(fd)
        return _listener(port)

    def _create(self, path: Path, port: int) -> socket.socket:
        path.touch(mode=0o600, exist_ok=True)
        os.unshare(os.CLONE_NEWNET)
        _loopback_up()
        listener = _listener(port)
        own = f"/proc/{os.getpid()}/task/{threading.get_native_id()}/ns/net"
        result = self._run([self._mount, "--bind", own, str(path)])
        if result.returncode != 0:
            listener.close()
            message = f"could not keep the sandbox's network namespace: {_said(result)}"
            raise NetnsError(message)
        return listener

    def remove(self, path: Path) -> None:
        if os.path.ismount(path):
            result = self._run([self._umount, str(path)])
            if result.returncode != 0:
                result = self._run([self._umount, "--lazy", str(path)])
            if result.returncode != 0 or os.path.ismount(path):
                message = f"could not remove the sandbox's network namespace: {_said(result)}"
                raise NetnsError(message)
        path.unlink(missing_ok=True)


def _said(result: subprocess.CompletedProcess[bytes]) -> str:
    text = (result.stderr or result.stdout or b"").decode("utf-8", errors="replace").strip()
    return text or f"exit code {result.returncode}"
