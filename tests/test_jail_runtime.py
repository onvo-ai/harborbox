"""`JailRuntime` end to end: a real bubblewrap jail per command.

The lifecycle and file tests need no jail and always run. The execution
tests run real `bwrap` and are skipped on a host that cannot make an
unprivileged user namespace (most CI containers under Docker's default
seccomp profile); they stand for the server checks in docs/jail-runtime.md.

The image is a small layer from a fake registry whose `/usr` is the host's,
bound in read-only, so the jail has a shell and coreutils without a real
template build.
"""

# The paths are the sandbox's own /tmp, never this host's.
# ruff: noqa: S108

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from jail_support import (
    CopyMounter,
    FakeRegistry,
    Member,
    Upstream,
    bwrap_works,
    host_backed_layer,
    host_usr,
    layer,
    local_policy,
    open_to_the_jail_account,
    overlay_mounts_work,
)

import harborbox.jail.runtime as runtime_module
from harborbox.config import Settings
from harborbox.errors import (
    SandboxFileNotFoundError,
    SandboxMemoryExceededError,
    SandboxUnavailableError,
)
from harborbox.jail.bwrap import JailSpec
from harborbox.jail.cgroup import SandboxCgroup
from harborbox.jail.netns import NamespaceNetworks
from harborbox.jail.runtime import TIMEOUT_EXIT_CODE, JailRuntime
from harborbox.models import Sandbox
from harborbox.runtime_protocol import WarmPoolReservation
from harborbox.schemas import FileWriteRequest, RuntimeCommandRequest, RuntimeProcessRequest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

needs_bwrap = pytest.mark.skipif(not bwrap_works(), reason="this host cannot run bubblewrap jails")


def sandbox_record(**overrides: Any) -> Sandbox:  # noqa: ANN401 - heterogeneous columns
    values: dict[str, Any] = {
        "id": "sbx_test",
        "status": "created",
        "container_id": None,
        "container_name": None,
        "agent_token": "unused",
        "memory_mb": 256,
        "cpu": 1.0,
        "pids_limit": 128,
        "idle_timeout_seconds": 60,
        "metadata_": {"template": "base", "application": "toolspoke", "projectId": "p1"},
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
        "last_activity_at": datetime.now(UTC),
    }
    values.update(overrides)
    return Sandbox(**values)


def jail_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "runtime_backend": "jail",
        "jail_state_root": str(tmp_path / "state"),
        "jail_allow_unlimited": True,
        "jail_registry_endpoint": "registry.test:5000",
        "registry_username": "u",
        "registry_password": "p",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def registry_for(settings: Settings, *layers: bytes) -> FakeRegistry:
    image = settings.jail_image_for_template("base")
    repository, tag = image.split("/", 1)[1].rsplit(":", 1)
    return FakeRegistry(
        repository,
        tag,
        list(layers) or [host_backed_layer()],
        config={
            "config": {
                "Env": ["PATH=/usr/local/bin:/usr/bin:/bin", "FROM_IMAGE=yes"],
                "WorkingDir": "/workspace",
            }
        },
    )


@pytest.fixture
def real_overlay(tmp_path_factory: pytest.TempPathFactory) -> bool:
    return overlay_mounts_work(tmp_path_factory.mktemp("overlay-check"))


@contextlib.asynccontextmanager
async def jail_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    real_overlay: bool,
    settings: Settings | None = None,
    leave_mounted: bool = False,
    **parts: Any,  # noqa: ANN401 - JailRuntime's own keywords
) -> AsyncIterator[JailRuntime]:
    monkeypatch.setattr(
        runtime_module, "JailSpec", functools.partial(JailSpec, extra_ro_binds=host_usr())
    )
    settings = settings or jail_settings(tmp_path)
    if os.geteuid() == 0:
        # As root, jails run as the unprivileged account.
        open_to_the_jail_account(tmp_path)
    jail = JailRuntime(
        settings,
        registry_transport=registry_for(settings).transport(),
        mounter=None if real_overlay else CopyMounter(),
        **parts,
    )
    await jail.start()
    try:
        yield jail
    finally:
        await jail.close()
        # Sandboxes outlive a Harborbox restart, so close leaves their
        # systems and networks mounted; the tests do not leave them behind.
        sandboxes = Path(settings.jail_state_root) / "sandboxes"
        if leave_mounted:
            sandboxes = sandboxes / "none"
        for root in sandboxes.glob("*/root"):
            jail._mounter.unmount(root)
        for netns in sandboxes.glob("*/netns"):
            NamespaceNetworks().remove(netns)


@pytest.fixture
async def runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_overlay: bool,  # noqa: FBT001 - a fixture
) -> AsyncIterator[JailRuntime]:
    async with jail_runtime(tmp_path, monkeypatch, real_overlay=real_overlay) as jail:
        yield jail


async def started(runtime: JailRuntime, **overrides: Any) -> Sandbox:  # noqa: ANN401
    sandbox = sandbox_record(**overrides)
    begun = await runtime.start_sandbox(sandbox)
    sandbox.container_id = begun.id
    await runtime.wait_until_ready(sandbox)
    return sandbox


def command(text: str, **overrides: Any) -> RuntimeCommandRequest:  # noqa: ANN401
    values: dict[str, Any] = {"timeout_seconds": 20, "max_output_bytes": 65536}
    values.update(overrides)
    return RuntimeCommandRequest(command=text, **values)


class TestLifecycle:
    async def test_start_pause_resume_kill(self, runtime: JailRuntime, tmp_path: Path) -> None:
        sandbox = await started(runtime)
        folder = tmp_path / "state" / "sandboxes" / sandbox.id

        assert sandbox.container_id == "jail-sbx_test"
        assert (folder / "workspace").is_dir()
        assert await runtime.container_status(sandbox) == "running"

        await runtime.pause(sandbox, memory=True)
        assert await runtime.container_status(sandbox) == "paused"
        with pytest.raises(SandboxUnavailableError, match="not running"):
            await runtime.execute_command(sandbox, command("true"))
        assert (await runtime.resume(sandbox)).id == "jail-sbx_test"
        assert await runtime.container_status(sandbox) == "running"

        # Cold pause keeps the files: a later start finds them where they were.
        await runtime.write_file(sandbox, FileWriteRequest(path="/workspace/kept", content="yes"))
        await runtime.pause(sandbox, memory=False)
        assert await runtime.container_status(sandbox) == "exited"
        await runtime.start_sandbox(sandbox)
        assert (await runtime.read_file(sandbox, "/workspace/kept")).content == "yes"

        await runtime.kill(sandbox)
        assert not folder.exists()
        assert await runtime.container_status(sandbox) is None
        await runtime.kill(sandbox)  # twice is fine
        await runtime.pause(sandbox, memory=True)  # and so is pausing what is gone
        assert (await runtime.resume(sandbox)).id == "jail-sbx_test"  # resume starts afresh

    async def test_the_image_is_pulled_once_per_host(self, runtime: JailRuntime) -> None:
        first = await started(runtime, id="sbx_one")
        second = await started(runtime, id="sbx_two")
        state = [
            json.loads((runtime._sandboxes_root / s.id / "state.json").read_text())
            for s in (first, second)
        ]
        assert state[0]["rootfs"] == state[1]["rootfs"]

    async def test_the_system_is_mounted_while_in_use_and_unmounted_before_deletion(
        self, tmp_path: Path
    ) -> None:
        settings = jail_settings(tmp_path)
        mounter = CopyMounter()
        jail = JailRuntime(
            settings, registry_transport=registry_for(settings).transport(), mounter=mounter
        )
        await jail.start()
        try:
            sandbox = await started(jail)
            root = tmp_path / "state" / "sandboxes" / sandbox.id / "root"
            assert mounter.calls == [("mount", root)]
            assert (root.parent / "system" / "upper").is_dir()

            await jail.pause(sandbox, memory=True)
            assert mounter.is_mounted(root)
            await jail.pause(sandbox, memory=False)
            assert not mounter.is_mounted(root)
            await jail.resume(sandbox)
            assert mounter.is_mounted(root)

            await jail.kill(sandbox)
            assert mounter.calls[-1] == ("unmount", root)
            assert not root.parent.exists()
        finally:
            await jail.close()

    async def test_a_sandbox_keeps_its_image_when_the_template_moves_on(
        self, runtime: JailRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sandbox = await started(runtime)
        state_file = runtime._sandboxes_root / sandbox.id / "state.json"
        pinned = json.loads(state_file.read_text())["rootfs"]
        monkeypatch.setattr(
            Settings, "jail_image_for_template", lambda *_: "registry.test:5000/elsewhere:v9"
        )

        await runtime.pause(sandbox, memory=False)
        await runtime.resume(sandbox)

        assert json.loads(state_file.read_text())["rootfs"] == pinned

    async def test_a_sandbox_whose_image_is_gone_is_not_rebuilt_under_its_installs(
        self, runtime: JailRuntime
    ) -> None:
        sandbox = await started(runtime)
        folder = runtime._sandboxes_root / sandbox.id
        upper = folder / "system" / "upper"
        await runtime.pause(sandbox, memory=False)
        (upper / "installed").write_text("x")
        state = json.loads((folder / "state.json").read_text())
        state["rootfs"] = str(folder / "no-such-image")
        (folder / "state.json").write_text(json.dumps(state))

        with pytest.raises(SandboxUnavailableError, match="start a new sandbox"):
            await runtime.resume(sandbox)

    async def test_a_sandbox_with_no_changes_takes_the_image_again(
        self, runtime: JailRuntime
    ) -> None:
        sandbox = await started(runtime)
        folder = runtime._sandboxes_root / sandbox.id
        await runtime.pause(sandbox, memory=False)
        state = json.loads((folder / "state.json").read_text())
        good = state["rootfs"]
        state["rootfs"] = str(folder / "no-such-image")
        (folder / "state.json").write_text(json.dumps(state))

        await runtime.resume(sandbox)

        assert json.loads((folder / "state.json").read_text())["rootfs"] == good

    async def test_nothing_is_reserved_and_memory_is_the_hosts(self, runtime: JailRuntime) -> None:
        assert runtime.warm_pool_reservation() == WarmPoolReservation()
        assert await runtime.total_memory_mb() > 0
        assert 0 < await runtime.available_memory_mb() <= await runtime.total_memory_mb()

    async def test_a_configured_total_wins(self, tmp_path: Path) -> None:
        runtime = JailRuntime(jail_settings(tmp_path, total_memory_mb=4096))
        assert await runtime.total_memory_mb() == 4096  # noqa: PLR2004
        await runtime.close()

    async def test_unusable_ids_and_templates_are_refused(self, runtime: JailRuntime) -> None:
        with pytest.raises(SandboxUnavailableError, match="cannot name a folder"):
            await runtime.start_sandbox(sandbox_record(id="../escape"))
        with pytest.raises(SandboxUnavailableError, match="unknown template"):
            await runtime.start_sandbox(sandbox_record(id="sbx_x", metadata_={"template": "nope"}))

    async def test_a_registry_that_cannot_be_reached_fails_the_start(self, tmp_path: Path) -> None:
        settings = jail_settings(tmp_path)
        broken = FakeRegistry("other", "v1", [layer(Member("a", b"a"))])
        runtime = JailRuntime(settings, registry_transport=broken.transport())
        with pytest.raises(SandboxUnavailableError, match="could not prepare"):
            await runtime.start_sandbox(sandbox_record())
        await runtime.close()

    async def test_a_transport_error_fails_the_start(self, tmp_path: Path) -> None:
        import httpx  # noqa: PLC0415

        def refuse(request: httpx.Request) -> httpx.Response:
            message = "refused"
            raise httpx.ConnectError(message, request=request)

        runtime = JailRuntime(
            jail_settings(tmp_path), registry_transport=httpx.MockTransport(refuse)
        )
        with pytest.raises(SandboxUnavailableError, match="could not pull"):
            await runtime.start_sandbox(sandbox_record())
        await runtime.close()

    async def test_cgroup_ceilings_follow_the_sandbox(self, tmp_path: Path) -> None:
        root = tmp_path / "cgroup"
        root.mkdir()
        (root / "cgroup.controllers").write_text("cpu memory pids")
        settings = jail_settings(tmp_path, jail_cgroup_root=str(root), jail_allow_unlimited=False)
        # A stand-in mount: this test is about the cgroup, and may run without root.
        runtime = JailRuntime(
            settings, registry_transport=registry_for(settings).transport(), mounter=CopyMounter()
        )
        await runtime.start()
        sandbox = await started(runtime, memory_mb=300, cpu=0.5, pids_limit=99)

        folder = root / f"sandbox-{sandbox.id}"
        assert (folder / "memory.max").read_text() == str(300 * 1024 * 1024)
        assert (folder / "cpu.max").read_text() == "50000 100000"
        assert (folder / "pids.max").read_text() == "99"
        await runtime.kill(sandbox)
        assert not folder.exists()
        await runtime.close()


class TestFiles:
    async def test_round_trip(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        await runtime.write_file(sandbox, FileWriteRequest(path="/workspace/a/b.txt", content="hi"))
        await runtime.write_file(
            sandbox, FileWriteRequest(path="/tmp/bin", content="//4=", encoding="base64")
        )

        assert (await runtime.read_file(sandbox, "/workspace/a/b.txt")).content == "hi"
        binary = await runtime.read_file(sandbox, "/tmp/bin")
        assert (binary.encoding, binary.content) == ("base64", "//4=")
        listing = await runtime.list_files(sandbox, "/workspace/a")
        assert [(e.name, e.type, e.size) for e in listing.entries] == [("b.txt", "file", 2)]
        assert [e.type for e in (await runtime.list_files(sandbox, "/workspace")).entries] == [
            "directory"
        ]
        await runtime.remove_file(sandbox, "/workspace/a")
        with pytest.raises(SandboxFileNotFoundError):
            await runtime.read_file(sandbox, "/workspace/a/b.txt")
        with pytest.raises(SandboxFileNotFoundError):
            await runtime.list_files(sandbox, "/workspace/a")
        with pytest.raises(SandboxFileNotFoundError):
            await runtime.remove_file(sandbox, "/workspace/a")

    async def test_paths_outside_the_folders_are_refused(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)
        for call in (
            runtime.read_file(sandbox, "/etc/passwd"),
            runtime.write_file(sandbox, FileWriteRequest(path="/etc/x", content="x")),
            runtime.list_files(sandbox, "/"),
            runtime.remove_file(sandbox, "/workspace"),
        ):
            with pytest.raises(SandboxUnavailableError):
                await call

    async def test_streamed_uploads(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
            for part in parts:
                yield part

        uploaded = await runtime.write_file_stream(
            sandbox, "/workspace/up/file", chunks(b"ab", b"cd")
        )
        assert uploaded.size == 4  # noqa: PLR2004
        assert (await runtime.read_file(sandbox, "/workspace/up/file")).content == "abcd"

        runtime.settings.max_upload_bytes = 3
        with pytest.raises(SandboxUnavailableError, match="limit"):
            await runtime.write_file_stream(sandbox, "/workspace/big", chunks(b"ab", b"cd"))
        with pytest.raises(SandboxUnavailableError):
            await runtime.write_file_stream(sandbox, "/etc/x", chunks(b"a"))


@needs_bwrap
class TestExecution:
    async def test_a_process_with_stdin(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        result = await runtime.execute_process(
            sandbox,
            RuntimeProcessRequest(
                executable="cat",
                args=[],
                stdin='{"op":"x"}\n',
                timeout_seconds=20,
                max_output_bytes=65536,
            ),
        )

        assert result.exit_code == 0
        assert result.logs.stdout == ['{"op":"x"}']
        assert result.error is None

    async def test_output_keeps_the_old_execd_shape(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        result = await runtime.execute_command(
            sandbox, command("printf 'a\\n\\nb\\r\\nc'; echo oops >&2; exit 3")
        )

        assert result.logs.stdout == ["a", "\n", "b", "c"]
        assert result.logs.stderr == ["oops"]
        assert result.exit_code == 3  # noqa: PLR2004

    async def test_who_and_where_the_command_runs(
        self, runtime: JailRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HARBORBOX_DATABASE_URL", "postgres://secret")
        sandbox = await started(runtime)

        result = await runtime.execute_command(
            sandbox,
            command(
                "id -u; id -g; pwd; "
                'echo "$HOME $FROM_IMAGE $MINE ${HARBORBOX_DATABASE_URL:-unset}"; hostname; '
                "ls /sys/class/net 2>/dev/null "
                "|| cat /proc/net/dev | tail -n +3 | cut -d: -f1",
                env={"MINE": "mine"},
                cwd="/workspace/agent-a",
            ),
        )

        lines = result.logs.stdout
        # Root by name only: the jail's own user namespace, no capabilities.
        assert lines[:4] == ["0", "0", "/workspace/agent-a", "/workspace yes mine unset"]
        assert lines[4] == "sandbox"
        # No network: loopback at most.
        assert [line.strip() for line in lines[5:]] in (["lo"], [])

    async def test_the_whole_system_is_writable_and_lasts(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        result = await runtime.execute_command(
            sandbox,
            command(
                "echo installed > /etc/tool.conf && mkdir -p /opt/tool && echo v1 > /opt/tool/v "
                "&& echo w > /workspace/w && echo t > /tmp/t && cat /workspace/w /tmp/t"
            ),
        )
        assert result.logs.stdout == ["w", "t"]
        assert (await runtime.read_file(sandbox, "/tmp/t")).content == "t\n"

        # Another command, then a cold pause and a start: still there.
        later = await runtime.execute_command(sandbox, command("cat /etc/tool.conf /opt/tool/v"))
        assert later.logs.stdout == ["installed", "v1"]
        await runtime.pause(sandbox, memory=False)
        await runtime.resume(sandbox)
        again = await runtime.execute_command(sandbox, command("cat /etc/tool.conf /opt/tool/v"))
        assert again.logs.stdout == ["installed", "v1"]

    async def test_sandboxes_do_not_see_each_others_installs(self, runtime: JailRuntime) -> None:
        first = await started(runtime, id="sbx_one")
        second = await started(runtime, id="sbx_two")

        await runtime.execute_command(first, command("echo one > /etc/mine"))
        result = await runtime.execute_command(
            second, command("cat /etc/mine 2>/dev/null || echo none")
        )

        assert result.logs.stdout == ["none"]
        # And the shared image was not written through.
        state = json.loads((runtime._sandboxes_root / "sbx_one" / "state.json").read_text())
        assert not (Path(state["rootfs"]) / "etc" / "mine").exists()

    async def test_kill_throws_the_installs_away(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)
        await runtime.execute_command(sandbox, command("echo x > /etc/gone"))

        await runtime.kill(sandbox)
        await runtime.resume(sandbox)  # starts afresh
        result = await runtime.execute_command(
            sandbox, command("cat /etc/gone 2>/dev/null || echo none")
        )

        assert result.logs.stdout == ["none"]

    async def test_the_host_usr_bound_for_the_tests_stays_read_only(
        self, runtime: JailRuntime
    ) -> None:
        sandbox = await started(runtime)

        result = await runtime.execute_command(
            sandbox, command("touch /usr/x 2>/dev/null && echo wrote || echo refused")
        )

        assert result.logs.stdout == ["refused"]

    async def test_files_written_by_the_api_are_seen_inside(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)
        await runtime.write_file(
            sandbox, FileWriteRequest(path="/workspace/in.txt", content="from api")
        )

        result = await runtime.execute_command(sandbox, command("cat /workspace/in.txt"))

        assert result.logs.stdout == ["from api"]

    async def test_a_symlink_made_inside_does_not_reach_the_host(
        self, runtime: JailRuntime
    ) -> None:
        sandbox = await started(runtime)
        await runtime.execute_command(sandbox, command("ln -s /proc/1/environ /workspace/leak"))

        with pytest.raises(SandboxUnavailableError, match="symlink"):
            await runtime.read_file(sandbox, "/workspace/leak")

    async def test_a_timeout_kills_the_command(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        begun = time.monotonic()
        result = await runtime.execute_command(
            sandbox, command("sleep 30 & sleep 30", timeout_seconds=1)
        )

        assert time.monotonic() - begun < 10  # noqa: PLR2004
        assert result.exit_code == TIMEOUT_EXIT_CODE
        assert result.error is not None
        assert result.error.name == "TimeoutError"

    async def test_output_is_bounded(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        result = await runtime.execute_command(
            sandbox, command("yes 0123456789 | head -c 100000", max_output_bytes=1000)
        )

        assert result.logs.truncated
        assert sum(len(line) + 1 for line in result.logs.stdout) <= 1100  # noqa: PLR2004
        assert result.exit_code == 0

    async def test_a_killed_command_reports_its_signal(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        result = await runtime.execute_command(sandbox, command("kill -9 $$"))

        assert result.exit_code in (137, 9 + 128)

    async def test_a_command_that_never_reads_stdin(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        result = await runtime.execute_process(
            sandbox,
            RuntimeProcessRequest(
                executable="true",
                args=[],
                stdin="x" * 1_000_000,
                timeout_seconds=20,
                max_output_bytes=65536,
            ),
        )

        assert result.exit_code == 0

    async def test_kill_stops_what_is_running(self, runtime: JailRuntime) -> None:
        sandbox = await started(runtime)

        running = asyncio.ensure_future(runtime.execute_command(sandbox, command("sleep 30")))
        await asyncio.sleep(0.5)
        await runtime.kill(sandbox)
        result = await asyncio.wait_for(running, 10)

        assert result.exit_code != 0

    async def test_a_memory_kill_is_reported_as_one(
        self, runtime: JailRuntime, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        root = tmp_path / "cgroup"
        root.mkdir()
        (root / "cgroup.controllers").write_text("cpu memory pids")
        runtime._cgroup_root = root
        sandbox = await started(runtime)
        counts = iter([0, 1])
        monkeypatch.setattr(SandboxCgroup, "oom_kills", lambda _self: next(counts))

        with pytest.raises(SandboxMemoryExceededError):
            await runtime.execute_command(sandbox, command("true"))


# -- the network ----------------------------------------------------------------

needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="sandbox networks need root")

# What a sandbox's command does to reach the outside: Python's urllib, which
# honours the proxy settings as apt, npm and pip do.
FETCH = """
import sys, urllib.request, urllib.error
try:
    print(urllib.request.urlopen(sys.argv[1], timeout=10).read().decode())
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode().strip())
"""

DIRECT = """
import socket, sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5)
    print("connected")
except OSError as e:
    print(type(e).__name__)
"""


# The host's own interpreter, seen through its /usr; a link elsewhere (such
# as /etc/alternatives) would not resolve inside the jail.
HOST_PYTHON = os.path.realpath(shutil.which("python3") or "/usr/bin/python3")
needs_python = pytest.mark.skipif(
    not HOST_PYTHON.startswith("/usr/"), reason="the host's python3 is not under /usr"
)


def python(script: str, *args: str) -> RuntimeCommandRequest:
    quoted = " ".join(f"'{arg}'" for arg in args)
    return command(f"{HOST_PYTHON} -I -c '{script.replace(chr(39), chr(34))}' {quoted}")


class TestNetwork:
    @needs_bwrap
    async def test_without_egress_a_jail_has_no_network(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        real_overlay: bool,  # noqa: FBT001 - a fixture
    ) -> None:
        settings = jail_settings(tmp_path, jail_egress_enabled=False)
        async with jail_runtime(
            tmp_path, monkeypatch, real_overlay=real_overlay, settings=settings
        ) as jail:
            sandbox = await started(jail)
            result = await jail.execute_command(sandbox, command('echo "${HTTP_PROXY:-none}"'))
            assert result.logs.stdout == ["none"]
            assert not (tmp_path / "state" / "sandboxes" / sandbox.id / "netns").exists()

    @needs_root
    @needs_bwrap
    @needs_python
    async def test_the_allow_list_is_the_only_way_out(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        real_overlay: bool,  # noqa: FBT001 - a fixture
    ) -> None:
        upstream = Upstream()
        upstream.server = await asyncio.start_server(upstream.handle, "127.0.0.1", 0)
        port = upstream.port
        policy = local_policy(port, resolve=_answer)
        settings = jail_settings(tmp_path, jail_egress_allow="allowed.test")
        try:
            async with jail_runtime(
                tmp_path,
                monkeypatch,
                real_overlay=real_overlay,
                settings=settings,
                egress_policy=policy,
                leave_mounted=True,
            ) as jail:
                metadata = {"template": "base", "egressAllow": "extra.test, not a host"}
                sandbox = await started(jail, metadata_=metadata)
                netns = tmp_path / "state" / "sandboxes" / sandbox.id / "netns"
                assert os.path.ismount(netns)

                async def fetch(host: str) -> list[str]:
                    url = f"http://{host}:{port}/x"
                    return (await jail.execute_command(sandbox, python(FETCH, url))).logs.stdout

                assert await fetch("allowed.test") == ["hello from upstream"]
                assert await fetch("extra.test") == ["hello from upstream"]
                refused = await fetch("elsewhere.test")
                assert refused[0].startswith("403 harborbox egress: elsewhere.test is not")
                # The host's own loopback is not the jail's.
                direct = await jail.execute_command(sandbox, python(DIRECT, str(port)))
                assert direct.logs.stdout == ["ConnectionRefusedError"]

                # A cold pause closes the proxy; the next start opens it again
                # on the same namespace.
                await jail.pause(sandbox, memory=False)
                await jail.resume(sandbox)
                assert await fetch("allowed.test") == ["hello from upstream"]

            # As after a restart: a new runtime serves the kept namespace.
            async with jail_runtime(
                tmp_path,
                monkeypatch,
                real_overlay=real_overlay,
                settings=settings,
                egress_policy=policy,
            ) as jail:
                assert await fetch_again(jail, sandbox, port) == ["hello from upstream"]
                await jail.kill(sandbox)
                assert not netns.exists()
        finally:
            upstream.server.close()


async def _answer(host: str, _port: int) -> list[str]:
    if host.endswith(".test"):
        return ["127.0.0.1"]
    raise OSError(host)


async def fetch_again(jail: JailRuntime, sandbox: Sandbox, port: int) -> list[str]:
    url = f"http://allowed.test:{port}/x"
    return (await jail.execute_command(sandbox, python(FETCH, url))).logs.stdout
