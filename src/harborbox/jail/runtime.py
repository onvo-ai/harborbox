"""`SandboxRuntime` backed by bubblewrap jails instead of containers.

A sandbox here is a folder on the host:

- `system/upper`: everything the sandbox changed outside its two folders --
  `apt-get install`, global npm and pip installs, `/etc` -- laid over the
  template's shared image and mounted at `root/` as the sandbox's `/`
  (`harborbox.jail.overlay`). Installs last as long as the sandbox does.
- `workspace/` and `tmp/`: what its commands see as `/workspace` and `/tmp`.
- `netns`: its network namespace, kept here by a bind mount. It has only
  loopback, and on it the egress proxy, so the allow list is the only way out
  (`harborbox.jail.netns`, `harborbox.jail.egress`). Without root, jails get
  no network at all.
- a cgroup that holds its ceilings, and a note of which unpacked image its
  system sits on. A sandbox keeps that image for life: a new template image
  needs a new sandbox, because an overlay cannot change its lower layer.

Nothing runs between commands. A command is one jail, started for it and gone
when it ends. Harborbox runs as root to mount the systems; each jail runs as
one unprivileged host account (`jail_host_uid`), root in name only inside.

How the scheduler's lifecycle maps onto that:

- start: unpack the template's image if this host has not already, make the
  folders and the cgroup, mount the system. Milliseconds once the image is
  local.
- pause with memory, and resume: nothing to free or snapshot, so these only
  record the state the scheduler asked for. A cold pause also unmounts the
  system; the next command or resume mounts it again, unchanged.
- kill: stop anything still running, unmount, and delete the folders. As with
  an OpenSandbox snapshot, a killed sandbox's files and installs are gone; a
  caller that moves to a new sandbox copies `/workspace` across, as Toolspoke
  already does when a project changes template.

The execution contract is the API's, unchanged: `logs.stdout` and
`logs.stderr` are lists of lines in the shape execd sent before 1.1 (see
`opensandbox_runtime._LineShape`), bounded by `max_output_bytes`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from harborbox.errors import (
    SandboxFileNotFoundError,
    SandboxMemoryExceededError,
    SandboxUnavailableError,
)
from harborbox.jail.bwrap import TMP, WORKSPACE, JailSpec, bwrap_argv
from harborbox.jail.cgroup import CgroupLimits, SandboxCgroup, launcher, prepare_root
from harborbox.jail.egress import DEFAULT_ALLOW, EgressPolicy, parse_allow, serve_connection
from harborbox.jail.files import JailPathError, SandboxFiles
from harborbox.jail.netns import NamespaceNetworks, NetnsError, Networks
from harborbox.jail.overlay import Mounter, OverlayError, OverlayMounter
from harborbox.jail.rootfs import RegistryClient, Rootfs, RootfsCache, RootfsError, load_rootfs
from harborbox.runtime_protocol import StartedSandbox, WarmPoolReservation
from harborbox.schemas import (
    ExecutionError,
    FileEntry,
    FileListResponse,
    FileReadResponse,
    FileUploadResponse,
    FileWriteRequest,
    LogOutput,
    RuntimeCommandRequest,
    RuntimeExecutionResult,
    RuntimeProcessRequest,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    import httpx

    from harborbox.config import Settings
    from harborbox.models import Sandbox

logger = logging.getLogger(__name__)

STATE_FILE = "state.json"
TIMEOUT_EXIT_CODE = 124
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_LINE_BREAK = re.compile(r"(\r\n|\r|\n)")
_READ_CHUNK = 64 * 1024


def execd_lines(text: str) -> list[str]:
    r"""Split output into the chunks pre-1.1 execd sent, one per line.

    A line arrives without its terminator, an empty line arrives as a lone
    `"\n"`, `\r\n` counts as one terminator, and an unterminated tail arrives
    as it is.
    """
    pieces = _LINE_BREAK.split(text)
    lines: list[str] = []
    for index in range(0, len(pieces), 2):
        body = pieces[index]
        terminated = index + 1 < len(pieces)
        if terminated:
            lines.append(body or "\n")
        elif body:
            lines.append(body)
    return lines


@dataclass
class _Capture:
    """stdout and stderr together, bounded by one byte budget."""

    limit: int
    used: int = 0
    truncated: bool = False

    def __post_init__(self) -> None:
        self.stdout = bytearray()
        self.stderr = bytearray()

    def take(self, target: bytearray, chunk: bytes) -> None:
        remaining = max(0, self.limit - self.used)
        if len(chunk) > remaining:
            self.truncated = True
            chunk = chunk[:remaining]
        target += chunk
        self.used += len(chunk)


@dataclass(eq=False)
class _Running:
    process: asyncio.subprocess.Process
    cgroup: Path | None


class JailRuntime:
    """Runs every sandbox command in its own bubblewrap jail."""

    def __init__(
        self,
        settings: Settings,
        *,
        registry_transport: httpx.AsyncBaseTransport | None = None,
        mounter: Mounter | None = None,
        networks: Networks | None = None,
        egress_policy: EgressPolicy | None = None,
    ) -> None:
        self.settings = settings
        state_root = Path(settings.jail_state_root)
        # Only root can hand files to another account or switch to it. Run
        # as anyone else (a developer's laptop) and the jails run as that
        # user instead, which is also what the tests without root do.
        self._owner = (
            (settings.jail_host_uid, settings.jail_host_gid) if os.geteuid() == 0 else None
        )
        self._mounter = mounter or OverlayMounter(
            mount=settings.jail_mount_path, umount=settings.jail_umount_path
        )
        self._sandboxes_root = state_root / "sandboxes"
        self._registry = RegistryClient(
            insecure=settings.registry_insecure,
            username=settings.registry_username,
            password=settings.registry_password,
            timeout_seconds=settings.registry_timeout_seconds,
            transport=registry_transport,
        )
        self._images = RootfsCache(state_root / "rootfs", self._registry, owner=self._owner)
        self._cgroup_root = Path(settings.jail_cgroup_root) if settings.jail_cgroup_root else None
        self._running: dict[str, set[_Running]] = {}
        # Entering a network namespace and mounting it need root, as the
        # system mounts do; without it jails keep bubblewrap's empty one.
        self._egress = settings.jail_egress_enabled and self._owner is not None
        self._networks = networks or NamespaceNetworks(
            mount=settings.jail_mount_path, umount=settings.jail_umount_path
        )
        self._egress_policy = egress_policy or EgressPolicy()
        self._egress_allow = (*DEFAULT_ALLOW, *parse_allow(settings.jail_egress_allow))
        self._proxies: dict[str, asyncio.Server] = {}

    async def start(self) -> None:
        self._sandboxes_root.mkdir(parents=True, exist_ok=True)
        if self._owner is None:
            logger.warning(
                "jail runtime is not running as root: it cannot mount sandbox "
                "systems or switch jails to HARBORBOX_JAIL_HOST_UID"
            )
        if self._cgroup_root is not None:
            await asyncio.to_thread(prepare_root, self._cgroup_root)
        else:
            logger.warning(
                "jail runtime has no HARBORBOX_JAIL_CGROUP_ROOT: sandboxes run "
                "with no memory, CPU or process ceilings"
            )

    async def close(self) -> None:
        for running in list(self._running.values()):
            for item in list(running):
                await self._stop(item)
        for sandbox_id in list(self._proxies):
            await self._close_proxy(sandbox_id)
        await self._registry.close()

    def warm_pool_reservation(self) -> WarmPoolReservation:
        # Nothing to keep warm: a start is a folder and a cgroup.
        return WarmPoolReservation()

    async def total_memory_mb(self) -> int:
        if self.settings.total_memory_mb is not None:
            return self.settings.total_memory_mb
        return await asyncio.to_thread(_meminfo_mb, "MemTotal")

    async def available_memory_mb(self) -> int:
        available = await asyncio.to_thread(_meminfo_mb, "MemAvailable")
        return available if available > 0 else await self.total_memory_mb()

    # -- lifecycle -----------------------------------------------------------

    def _folder(self, sandbox: Sandbox) -> Path:
        if not _SAFE_ID.fullmatch(sandbox.id):
            message = f"sandbox id {sandbox.id!r} cannot name a folder"
            raise SandboxUnavailableError(message)
        return self._sandboxes_root / sandbox.id

    def _cgroup(self, sandbox: Sandbox) -> SandboxCgroup | None:
        if self._cgroup_root is None:
            return None
        return SandboxCgroup(self._cgroup_root, f"sandbox-{sandbox.id}")

    @staticmethod
    def _started(sandbox: Sandbox) -> StartedSandbox:
        return StartedSandbox(id=f"jail-{sandbox.id}", name=f"jail-{sandbox.id}")

    def _read_state(self, sandbox: Sandbox) -> dict[str, str] | None:
        try:
            state = json.loads((self._folder(sandbox) / STATE_FILE).read_text())
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) else None

    def _write_state(self, sandbox: Sandbox, **changes: str) -> None:
        folder = self._folder(sandbox)
        state = self._read_state(sandbox) or {}
        state.update(changes)
        staged = folder / f".{STATE_FILE}.{uuid.uuid4().hex}"
        staged.write_text(json.dumps(state))
        staged.replace(folder / STATE_FILE)

    async def _image(self, sandbox: Sandbox) -> Rootfs:
        template = sandbox.metadata_.get("template")
        try:
            image = self.settings.jail_image_for_template(template, sandbox.conformance_version)
        except KeyError as exc:
            message = f"unknown template {template!r}"
            raise SandboxUnavailableError(message) from exc
        state = self._read_state(sandbox) or {}
        cached = state.get("rootfs")
        if cached:
            # Pinned: the sandbox's installs sit on this image, and an
            # overlay's lower layer cannot change under it.
            if Path(cached).is_dir():
                return load_rootfs(Path(cached))
            if self._has_changes(sandbox):
                message = (
                    "the image this sandbox's system was built on is gone from "
                    "this host; start a new sandbox"
                )
                raise SandboxUnavailableError(message)
        try:
            rootfs = await self._images.ensure(image)
        except (RootfsError, OSError) as exc:
            message = f"could not prepare {image}: {exc}"
            raise SandboxUnavailableError(message) from exc
        except Exception as exc:  # httpx transport errors
            message = f"could not pull {image}: {exc}"
            raise SandboxUnavailableError(message) from exc
        self._write_state(sandbox, image=image, rootfs=str(rootfs.path))
        return rootfs

    def _system(self, sandbox: Sandbox) -> tuple[Path, Path, Path]:
        """Return the sandbox's upper layer, overlay work folder and mount point."""
        folder = self._folder(sandbox)
        return folder / "system" / "upper", folder / "system" / "work", folder / "root"

    def _has_changes(self, sandbox: Sandbox) -> bool:
        upper, _, _ = self._system(sandbox)
        return upper.is_dir() and any(upper.iterdir())

    def _give(self, path: Path) -> None:
        if self._owner is not None:
            os.chown(path, *self._owner, follow_symlinks=False)

    async def _mount_system(self, sandbox: Sandbox, rootfs: Rootfs) -> Path:
        upper, work, root = self._system(sandbox)
        if not self._mounter.is_mounted(root):
            for path in (upper, work, root):
                path.mkdir(parents=True, exist_ok=True)
            # The upper folder's owner and mode are those of the mounted `/`.
            self._give(upper)
            try:
                await asyncio.to_thread(
                    functools.partial(
                        self._mounter.mount, lower=rootfs.path, upper=upper, work=work, target=root
                    )
                )
            except (OverlayError, OSError) as exc:
                raise SandboxUnavailableError(str(exc)) from exc
        return root

    async def _unmount_system(self, sandbox: Sandbox) -> None:
        _, _, root = self._system(sandbox)
        try:
            await asyncio.to_thread(self._mounter.unmount, root)
        except (OverlayError, OSError) as exc:
            raise SandboxUnavailableError(str(exc)) from exc

    # -- network ---------------------------------------------------------------

    def _netns(self, sandbox: Sandbox) -> Path:
        return self._folder(sandbox) / "netns"

    def _allow(self, sandbox: Sandbox) -> tuple[str, ...]:
        extra = parse_allow((sandbox.metadata_ or {}).get("egressAllow", ""))
        return tuple(dict.fromkeys((*self._egress_allow, *extra)))

    async def _open_proxy(self, sandbox: Sandbox) -> None:
        """Serve the sandbox's egress proxy, making its namespace if needed."""
        if not self._egress or sandbox.id in self._proxies:
            return
        try:
            listener = await asyncio.to_thread(
                self._networks.listen, self._netns(sandbox), self.settings.jail_egress_port
            )
        except (NetnsError, OSError) as exc:
            message = f"cannot set up the sandbox's network: {exc}"
            raise SandboxUnavailableError(message) from exc
        if sandbox.id in self._proxies:  # another caller won the race
            listener.close()
            return
        handler = functools.partial(
            serve_connection, allow=self._allow(sandbox), policy=self._egress_policy
        )
        self._proxies[sandbox.id] = await asyncio.start_server(handler, sock=listener)

    async def _close_proxy(self, sandbox_id: str) -> None:
        server = self._proxies.pop(sandbox_id, None)
        if server is None:
            return
        server.close()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(5):
                await server.wait_closed()

    async def _remove_network(self, sandbox: Sandbox) -> None:
        await self._close_proxy(sandbox.id)
        if not self._egress:
            return
        try:
            await asyncio.to_thread(self._networks.remove, self._netns(sandbox))
        except (NetnsError, OSError) as exc:
            raise SandboxUnavailableError(str(exc)) from exc

    # -- lifecycle -------------------------------------------------------------

    async def start_sandbox(self, sandbox: Sandbox) -> StartedSandbox:
        folder = self._folder(sandbox)
        for name in ("workspace", "tmp"):
            (folder / name).mkdir(parents=True, exist_ok=True)
            self._give(folder / name)
        rootfs = await self._image(sandbox)
        await self._mount_system(sandbox, rootfs)
        await self._open_proxy(sandbox)
        cgroup = self._cgroup(sandbox)
        if cgroup is not None:
            await asyncio.to_thread(
                cgroup.create,
                CgroupLimits(
                    memory_mb=sandbox.memory_mb,
                    cpu=sandbox.cpu,
                    pids=sandbox.pids_limit,
                ),
            )
        self._write_state(sandbox, state="running")
        return self._started(sandbox)

    async def wait_until_ready(self, sandbox: Sandbox) -> None:
        if (self._read_state(sandbox) or {}).get("state") != "running":
            message = "the sandbox is not running"
            raise SandboxUnavailableError(message)

    async def pause(self, sandbox: Sandbox, *, memory: bool) -> None:
        if self._read_state(sandbox) is None:
            return
        if not memory:
            await self._close_proxy(sandbox.id)
            await self._unmount_system(sandbox)
        self._write_state(sandbox, state="paused" if memory else "stopped")

    async def resume(self, sandbox: Sandbox) -> StartedSandbox:
        if self._read_state(sandbox) is None:
            return await self.start_sandbox(sandbox)
        await self._mount_system(sandbox, await self._image(sandbox))
        await self._open_proxy(sandbox)
        self._write_state(sandbox, state="running")
        return self._started(sandbox)

    async def kill(self, sandbox: Sandbox) -> None:
        for item in list(self._running.pop(sandbox.id, set())):
            await self._stop(item)
        cgroup = self._cgroup(sandbox)
        if cgroup is not None:
            await asyncio.to_thread(cgroup.destroy)
        # Never delete through a mount: unmounted, or nothing.
        await self._remove_network(sandbox)
        await self._unmount_system(sandbox)
        folder = self._folder(sandbox)
        if folder.exists():
            # Renamed first, so a half-finished delete never looks like a
            # sandbox that still exists.
            doomed = folder.with_name(f".deleting-{sandbox.id}-{uuid.uuid4().hex}")
            folder.rename(doomed)
            await asyncio.to_thread(shutil.rmtree, doomed, ignore_errors=True)

    async def container_status(self, sandbox: Sandbox) -> str | None:
        state = (self._read_state(sandbox) or {}).get("state")
        return {"running": "running", "paused": "paused", "stopped": "exited"}.get(state or "")

    # -- execution -----------------------------------------------------------

    async def execute_command(
        self, sandbox: Sandbox, request: RuntimeCommandRequest
    ) -> RuntimeExecutionResult:
        return await self._run(
            sandbox,
            argv=["/bin/sh", "-c", request.command],
            stdin=None,
            env=request.env,
            cwd=request.cwd,
            timeout_seconds=request.timeout_seconds,
            max_output_bytes=request.max_output_bytes,
        )

    async def execute_process(
        self, sandbox: Sandbox, request: RuntimeProcessRequest
    ) -> RuntimeExecutionResult:
        return await self._run(
            sandbox,
            argv=[request.executable, *request.args],
            stdin=None if request.stdin is None else request.stdin.encode("utf-8"),
            env=request.env,
            cwd=request.cwd,
            timeout_seconds=request.timeout_seconds,
            max_output_bytes=request.max_output_bytes,
        )

    def _files(self, sandbox: Sandbox, default: str = WORKSPACE) -> SandboxFiles:
        folder = self._folder(sandbox)
        return SandboxFiles(
            {WORKSPACE: folder / "workspace", TMP: folder / "tmp"},
            default=default,
            owner=self._owner,
        )

    def _spec(  # noqa: PLR0913 - the jail's parts
        self,
        sandbox: Sandbox,
        *,
        rootfs: Rootfs,
        root: Path,
        argv: Sequence[str],
        env: dict[str, str],
        cwd: str | None,
    ) -> JailSpec:
        folder = self._folder(sandbox)
        environment = {"HOME": WORKSPACE, **self._proxy_env(), **rootfs.env, **env}
        directory = cwd or rootfs.workdir or WORKSPACE
        if not directory.startswith("/"):
            directory = f"{WORKSPACE}/{directory}"
        if any(directory == top or directory.startswith(f"{top}/") for top in (WORKSPACE, TMP)):
            # execd made a missing working folder; so does this, but only
            # inside the sandbox's own folders.
            try:
                self._files(sandbox).make_folder(directory)
            except (JailPathError, OSError) as exc:
                message = f"cannot use {directory} as the working folder: {exc}"
                raise SandboxUnavailableError(message) from exc
        return JailSpec(
            root=root,
            workspace=folder / "workspace",
            tmp=folder / "tmp",
            argv=argv,
            env=environment,
            cwd=directory,
            share_network=self._egress,
        )

    def _proxy_env(self) -> dict[str, str]:
        if not self._egress:
            return {}
        proxy = f"http://127.0.0.1:{self.settings.jail_egress_port}"
        names = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
        local = "localhost,127.0.0.1,::1"
        return {**dict.fromkeys(names, proxy), "NO_PROXY": local, "no_proxy": local}

    async def _run(  # noqa: PLR0913 - the request's own fields
        self,
        sandbox: Sandbox,
        *,
        argv: Sequence[str],
        stdin: bytes | None,
        env: dict[str, str],
        cwd: str | None,
        timeout_seconds: int,
        max_output_bytes: int,
    ) -> RuntimeExecutionResult:
        await self.wait_until_ready(sandbox)
        rootfs = await self._image(sandbox)
        root = await self._mount_system(sandbox, rootfs)
        await self._open_proxy(sandbox)
        spec = self._spec(sandbox, rootfs=rootfs, root=root, argv=argv, env=env, cwd=cwd)
        command = bwrap_argv(self.settings.jail_bwrap_path, spec)
        if self._owner is not None:
            uid, gid = self._owner
            command = [
                self.settings.jail_setpriv_path,
                f"--reuid={uid}",
                f"--regid={gid}",
                "--clear-groups",
                "--",
                *command,
            ]
        if self._egress:
            # Joined as root, before giving it up: the sandbox's namespace,
            # which bubblewrap then keeps (`--share-net`).
            command = [
                self.settings.jail_nsenter_path,
                f"--net={self._netns(sandbox)}",
                "--",
                *command,
            ]
        cgroup = self._cgroup(sandbox)
        command_cgroup: Path | None = None
        oom_before = 0
        if cgroup is not None:
            oom_before = cgroup.oom_kills()
            command_cgroup = cgroup.command(f"command-{uuid.uuid4().hex}")
            command = [*launcher(command_cgroup), *command]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # Only what bwrap itself needs; the jail's own environment is set
            # with --setenv after --clearenv.
            env={"PATH": os.environ.get("PATH", "/usr/sbin:/usr/bin:/sbin:/bin")},
            start_new_session=True,
        )
        running = _Running(process=process, cgroup=command_cgroup)
        self._running.setdefault(sandbox.id, set()).add(running)
        capture = _Capture(max_output_bytes)
        timed_out = False
        try:
            readers = asyncio.gather(
                _drain(process.stdout, capture, capture.stdout),
                _drain(process.stderr, capture, capture.stderr),
                _feed(process.stdin, stdin),
            )
            try:
                async with asyncio.timeout(timeout_seconds):
                    await readers
                    await process.wait()
            except TimeoutError:
                timed_out = True
                await self._stop(running)
                readers.cancel()
                await asyncio.gather(readers, return_exceptions=True)
        finally:
            await self._stop(running)
            self._running.get(sandbox.id, set()).discard(running)
        if cgroup is not None and cgroup.oom_kills() > oom_before:
            raise SandboxMemoryExceededError(sandbox.memory_mb)
        return _result(
            capture, process.returncode, timed_out=timed_out, timeout_seconds=timeout_seconds
        )

    async def _stop(self, running: _Running) -> None:
        """Make sure nothing of a command is left, and wait for it."""
        process = running.process
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        if running.cgroup is not None:
            await asyncio.to_thread(SandboxCgroup.kill, running.cgroup)
        with contextlib.suppress(ProcessLookupError):
            await process.wait()

    # -- files ---------------------------------------------------------------

    async def read_file(self, sandbox: Sandbox, path: str) -> FileReadResponse:
        await self.wait_until_ready(sandbox)
        try:
            content = await asyncio.to_thread(self._files(sandbox).read, path)
        except (FileNotFoundError, IsADirectoryError) as exc:
            raise SandboxFileNotFoundError(path) from exc
        except (JailPathError, OSError) as exc:
            raise SandboxUnavailableError(str(exc)) from exc
        try:
            return FileReadResponse(path=path, content=content.decode("utf-8"), encoding="utf-8")
        except UnicodeDecodeError:
            return FileReadResponse(
                path=path,
                content=base64.b64encode(content).decode("ascii"),
                encoding="base64",
            )

    async def write_file(self, sandbox: Sandbox, request: FileWriteRequest) -> FileReadResponse:
        content = (
            request.content.encode("utf-8")
            if request.encoding == "utf-8"
            else base64.b64decode(request.content, validate=True)
        )
        await self.wait_until_ready(sandbox)
        try:
            await asyncio.to_thread(self._files(sandbox).write, request.path, content)
        except (JailPathError, OSError) as exc:
            raise SandboxUnavailableError(str(exc)) from exc
        return FileReadResponse(
            path=request.path, content=request.content, encoding=request.encoding
        )

    async def write_file_stream(
        self,
        sandbox: Sandbox,
        path: str,
        content: AsyncIterator[bytes],
    ) -> FileUploadResponse:
        await self.wait_until_ready(sandbox)
        files = self._files(sandbox)
        size = 0
        # Spooled first, so a sandbox never sees half an upload, and an
        # upload over the limit never touches its folder at all.
        with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as upload:
            async for chunk in content:
                size += len(chunk)
                if size > self.settings.max_upload_bytes:
                    message = "file upload exceeds configured limit"
                    raise SandboxUnavailableError(message)
                upload.write(chunk)
            upload.seek(0)

            def copy() -> None:
                fd = files.open_for_write(path)
                with os.fdopen(fd, "wb") as handle:
                    shutil.copyfileobj(upload, handle)

            try:
                await asyncio.to_thread(copy)
            except (JailPathError, OSError) as exc:
                raise SandboxUnavailableError(str(exc)) from exc
        return FileUploadResponse(path=path, size=size)

    async def list_files(self, sandbox: Sandbox, path: str) -> FileListResponse:
        await self.wait_until_ready(sandbox)
        try:
            entries = await asyncio.to_thread(self._files(sandbox).list, path)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise SandboxFileNotFoundError(path) from exc
        except (JailPathError, OSError) as exc:
            raise SandboxUnavailableError(str(exc)) from exc
        return FileListResponse(
            path=path,
            entries=[
                FileEntry(
                    name=entry.name,
                    path=entry.path,
                    type="directory" if entry.is_dir else "file",
                    size=entry.size,
                )
                for entry in entries
            ],
        )

    async def remove_file(self, sandbox: Sandbox, path: str) -> None:
        await self.wait_until_ready(sandbox)
        try:
            await asyncio.to_thread(self._files(sandbox).remove, path)
        except FileNotFoundError as exc:
            raise SandboxFileNotFoundError(path) from exc
        except (JailPathError, OSError) as exc:
            raise SandboxUnavailableError(str(exc)) from exc


async def _drain(stream: asyncio.StreamReader | None, capture: _Capture, target: bytearray) -> None:
    if stream is None:
        return
    while chunk := await stream.read(_READ_CHUNK):
        # Read to the end even past the budget, so a chatty command is never
        # blocked on a full pipe; what is over the budget is dropped.
        capture.take(target, chunk)


async def _feed(stream: asyncio.StreamWriter | None, data: bytes | None) -> None:
    if stream is None:
        return
    try:
        if data:
            stream.write(data)
            await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        # The command exited without reading all of its input. That is its
        # business; the exit code says how it went.
        pass
    finally:
        stream.close()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await stream.wait_closed()


def _result(
    capture: _Capture, returncode: int | None, *, timed_out: bool, timeout_seconds: int
) -> RuntimeExecutionResult:
    exit_code = returncode
    if exit_code is not None and exit_code < 0:
        exit_code = 128 - exit_code  # killed by signal N reads as 128+N
    error = None
    if timed_out:
        exit_code = TIMEOUT_EXIT_CODE
        error = ExecutionError(
            name="TimeoutError",
            value=f"the command did not finish within {timeout_seconds}s",
            traceback=[],
        )
    return RuntimeExecutionResult(
        logs=LogOutput(
            stdout=execd_lines(capture.stdout.decode("utf-8", errors="replace")),
            stderr=execd_lines(capture.stderr.decode("utf-8", errors="replace")),
            truncated=capture.truncated,
        ),
        error=error,
        exit_code=exit_code,
    )


def _meminfo_mb(key: str) -> int:
    try:
        with Path("/proc/meminfo").open(encoding="utf-8") as handle:
            for line in handle:
                if line.startswith(f"{key}:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return 0
