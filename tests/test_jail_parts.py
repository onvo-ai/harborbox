"""The jail runtime's parts, each without running a jail.

The bubblewrap command line, the cgroup files, the host-side file API and
image unpacking are each pure enough to test on their own. Unpacking and the
file API are where hostile input arrives -- a caller's Dockerfile decides
what is in a layer, a sandbox decides what is in its folder -- so most of
these tests are refusals.
"""

# The paths are the sandbox's own /tmp, never this host's.
# ruff: noqa: S108

from __future__ import annotations

import asyncio
import os
from pathlib import Path, PurePosixPath

import httpx
import pytest
from jail_support import FakeRegistry, Member, layer

from harborbox.jail.bwrap import JailSpec, bwrap_argv
from harborbox.jail.cgroup import (
    CgroupError,
    CgroupLimits,
    SandboxCgroup,
    launcher,
    prepare_root,
)
from harborbox.jail.files import JailPathError, SandboxFiles
from harborbox.jail.rootfs import (
    COMPLETE_MARKER,
    ImageReference,
    RegistryClient,
    RootfsCache,
    RootfsError,
    apply_layer,
    finish_tree,
)
from harborbox.jail.runtime import execd_lines


class TestExecdLines:
    """The line shape Toolspoke parses, from before execd 1.1."""

    @pytest.mark.parametrize(
        ("text", "lines"),
        [
            ("", []),
            ("one", ["one"]),
            ("one\ntwo\n", ["one", "two"]),
            ("one\n\ntwo", ["one", "\n", "two"]),
            ("crlf\r\nnext\r\n", ["crlf", "next"]),
            ("bare\rreturn", ["bare", "return"]),
            ('{"ok":true}\n', ['{"ok":true}']),
        ],
    )
    def test_shape(self, text: str, lines: list[str]) -> None:
        assert execd_lines(text) == lines


class TestBwrapArgv:
    def spec(self, **overrides: object) -> JailSpec:
        values: dict[str, object] = {
            "rootfs": Path("/state/rootfs/sha256-abc"),
            "workspace": Path("/state/sandboxes/sbx/workspace"),
            "tmp": Path("/state/sandboxes/sbx/tmp"),
            "argv": ["node", "-e", "1"],
            "env": {"PATH": "/usr/bin", "SECRET": "x"},
        }
        values.update(overrides)
        return JailSpec(**values)  # type: ignore[arg-type]

    def test_the_jail_is_closed_by_default(self) -> None:
        argv = bwrap_argv("bwrap", self.spec())

        for flag in (
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
        ):
            assert flag in argv
        assert "--share-net" not in argv
        assert argv[argv.index("--uid") + 1] == "10001"
        assert argv[argv.index("--gid") + 1] == "10001"

    def test_the_image_is_read_only_and_only_the_sandbox_folders_are_writable(self) -> None:
        argv = bwrap_argv("bwrap", self.spec())

        root = argv.index("--ro-bind")
        assert argv[root + 1 : root + 3] == ["/state/rootfs/sha256-abc", "/"]
        writable = [argv[i + 1 : i + 3] for i, arg in enumerate(argv) if arg == "--bind"]
        assert writable == [
            ["/state/sandboxes/sbx/workspace", "/workspace"],
            ["/state/sandboxes/sbx/tmp", "/tmp"],
        ]

    def test_the_command_and_its_environment_come_last(self) -> None:
        argv = bwrap_argv("bwrap", self.spec(cwd="/workspace/agent-a"))

        assert argv[argv.index("--chdir") + 1] == "/workspace/agent-a"
        assert argv.index("--clearenv") < argv.index("--setenv")
        assert argv[-4:] == ["--", "node", "-e", "1"]

    def test_network_is_opt_in(self) -> None:
        assert "--share-net" in bwrap_argv("bwrap", self.spec(share_network=True))

    def test_extra_binds_follow_the_root(self) -> None:
        argv = bwrap_argv("bwrap", self.spec(extra_ro_binds=((Path("/usr"), "/usr"),)))

        binds = [i for i, arg in enumerate(argv) if arg == "--ro-bind"]
        assert argv[binds[1] + 1 : binds[1] + 3] == ["/usr", "/usr"]

    def test_a_command_is_required(self) -> None:
        with pytest.raises(ValueError, match="command"):
            bwrap_argv("bwrap", self.spec(argv=[]))


def fake_cgroup_root(tmp_path: Path, controllers: str = "cpuset cpu io memory pids") -> Path:
    root = tmp_path / "cgroup"
    root.mkdir()
    (root / "cgroup.controllers").write_text(controllers)
    return root


class TestCgroup:
    def test_prepare_root_enables_the_three_controllers(self, tmp_path: Path) -> None:
        root = fake_cgroup_root(tmp_path)

        prepare_root(root)

        assert (root / "cgroup.subtree_control").read_text() == "+memory +cpu +pids"

    def test_a_folder_that_is_not_a_cgroup_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(CgroupError, match="not a cgroup v2 folder"):
            prepare_root(tmp_path)

    def test_a_missing_controller_is_named(self, tmp_path: Path) -> None:
        with pytest.raises(CgroupError, match="pids"):
            prepare_root(fake_cgroup_root(tmp_path, "cpu memory"))

    def test_a_root_that_cannot_delegate_is_refused(self, tmp_path: Path) -> None:
        root = fake_cgroup_root(tmp_path)
        (root / "cgroup.subtree_control").mkdir()  # writing it fails

        with pytest.raises(CgroupError, match="no processes"):
            prepare_root(root)

    def test_create_writes_the_ceilings(self, tmp_path: Path) -> None:
        root = fake_cgroup_root(tmp_path)
        cgroup = SandboxCgroup(root, "sandbox-a")
        cgroup.path.mkdir()
        (cgroup.path / "memory.swap.max").write_text("max")

        cgroup.create(CgroupLimits(memory_mb=512, cpu=1.5, pids=256))

        assert (cgroup.path / "memory.max").read_text() == str(512 * 1024 * 1024)
        assert (cgroup.path / "memory.swap.max").read_text() == "0"
        assert (cgroup.path / "cpu.max").read_text() == "150000 100000"
        assert (cgroup.path / "pids.max").read_text() == "256"

    def test_oom_kills_are_read_from_memory_events(self, tmp_path: Path) -> None:
        cgroup = SandboxCgroup(fake_cgroup_root(tmp_path), "sandbox-a")
        assert cgroup.oom_kills() == 0
        cgroup.path.mkdir()
        (cgroup.path / "memory.events").write_text("low 0\nhigh 0\nmax 4\noom 2\noom_kill 2\n")
        assert cgroup.oom_kills() == 2  # noqa: PLR2004
        (cgroup.path / "memory.events").write_text("low 0\n")
        assert cgroup.oom_kills() == 0

    def test_kill_and_destroy_remove_the_folders(self, tmp_path: Path) -> None:
        cgroup = SandboxCgroup(fake_cgroup_root(tmp_path), "sandbox-a")
        cgroup.create(CgroupLimits(memory_mb=256, cpu=1.0, pids=64))
        command = cgroup.command("command-1")
        (command / "cgroup.procs").write_text("")

        SandboxCgroup.kill(command)
        assert not command.exists()

        cgroup.command("command-2")
        cgroup.destroy()
        assert not cgroup.path.exists()
        cgroup.destroy()  # twice is fine

    def test_the_launcher_joins_the_cgroup_before_it_becomes_the_command(
        self, tmp_path: Path
    ) -> None:
        folder = tmp_path / "command"
        folder.mkdir()

        argv = [*launcher(folder), "/bin/sh", "-c", "echo $$"]
        process = asyncio.run(_output(argv))

        assert (folder / "cgroup.procs").read_text().strip() == process.strip()


async def _output(argv: list[str]) -> str:
    process = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE)
    stdout, _ = await process.communicate()
    return stdout.decode()


class TestSandboxFiles:
    def files(self, tmp_path: Path) -> SandboxFiles:
        for name in ("workspace", "tmp"):
            (tmp_path / name).mkdir()
        return SandboxFiles(
            {"/workspace": tmp_path / "workspace", "/tmp": tmp_path / "tmp"},
            default="/workspace",
        )

    def test_write_read_list_remove(self, tmp_path: Path) -> None:
        files = self.files(tmp_path)

        files.write("/workspace/a/b/c.txt", b"hello")
        files.write("notes.txt", b"relative")
        files.write("/tmp/upload.bin", b"\x00\x01")

        assert files.read("/workspace/a/b/c.txt") == b"hello"
        assert (tmp_path / "workspace" / "notes.txt").read_bytes() == b"relative"
        assert [(e.name, e.path, e.is_dir, e.size) for e in files.list("/workspace")] == [
            ("a", "/workspace/a", True, 0),
            ("notes.txt", "/workspace/notes.txt", False, 8),
        ]
        files.remove("/workspace/a")
        files.remove("/tmp/upload.bin")
        assert [e.name for e in files.list("/workspace")] == ["notes.txt"]
        assert files.list("/tmp") == []

    def test_dot_dot_cannot_climb_out(self, tmp_path: Path) -> None:
        files = self.files(tmp_path)

        with pytest.raises(JailPathError):
            files.write("/workspace/../../etc/passwd", b"x")
        files.write("/workspace/x/../y.txt", b"y")
        assert files.read("/workspace/y.txt") == b"y"

    @pytest.mark.parametrize(
        "path", ["/", "/etc/passwd", "/proc/self/environ", "/workspaces/x", "/tmpfoo"]
    )
    def test_only_the_two_folders_are_reachable(self, tmp_path: Path, path: str) -> None:
        with pytest.raises(JailPathError):
            self.files(tmp_path).read(path)

    def test_a_symlink_planted_by_the_sandbox_is_never_followed(self, tmp_path: Path) -> None:
        files = self.files(tmp_path)
        secret = tmp_path / "secret"
        secret.write_text("host")
        workspace = tmp_path / "workspace"
        (workspace / "leak").symlink_to(secret)
        (workspace / "door").symlink_to(tmp_path)

        with pytest.raises(JailPathError, match="symlink"):
            files.read("/workspace/leak")
        with pytest.raises(JailPathError, match="symlink"):
            files.write("/workspace/leak", b"overwritten")
        with pytest.raises(JailPathError, match="symlink"):
            files.read("/workspace/door/secret")
        with pytest.raises(JailPathError, match="symlink"):
            files.write("/workspace/door/new", b"x")
        with pytest.raises(JailPathError, match="symlink"):
            files.list("/workspace/door")
        assert secret.read_text() == "host"
        assert not (tmp_path / "new").exists()
        # Removing the link removes the link, not what it points at.
        files.remove("/workspace/door")
        assert tmp_path.exists()
        assert secret.exists()

    def test_missing_paths_are_not_found(self, tmp_path: Path) -> None:
        files = self.files(tmp_path)

        with pytest.raises(FileNotFoundError):
            files.read("/workspace/missing")
        with pytest.raises(FileNotFoundError):
            files.list("/workspace/missing")
        with pytest.raises(FileNotFoundError):
            files.remove("/workspace/missing")

    def test_folders_and_special_files_are_not_read_as_files(self, tmp_path: Path) -> None:
        files = self.files(tmp_path)
        files.make_folder("/workspace/a/b")
        os.mkfifo(tmp_path / "workspace" / "pipe")

        assert (tmp_path / "workspace" / "a" / "b").is_dir()
        with pytest.raises(IsADirectoryError):
            files.read("/workspace")
        with pytest.raises(OSError):  # noqa: PT011 - EISDIR from the open itself
            files.read("/workspace/a")
        with pytest.raises(JailPathError, match="mount point"):
            files.remove("/workspace")
        with pytest.raises(JailPathError, match="folder"):
            files.write("/tmp", b"x")


class TestApplyLayer:
    def unpack(self, tmp_path: Path, *layers: bytes) -> Path:
        tree = tmp_path / "tree"
        tree.mkdir()
        for index, content in enumerate(layers):
            blob = tmp_path / f"layer-{index}"
            blob.write_bytes(content)
            apply_layer(blob, tree)
        return tree

    def test_layers_stack_and_whiteouts_remove(self, tmp_path: Path) -> None:
        tree = self.unpack(
            tmp_path,
            layer(
                Member("etc", kind="dir"),
                Member("etc/keep", b"keep"),
                Member("etc/gone", b"gone"),
                Member("opt", kind="dir"),
                Member("opt/old", b"old"),
                Member("opt/sub", kind="dir"),
                Member("opt/sub/deep", b"deep"),
                Member("ro", kind="dir", mode=0o555),
            ),
            layer(
                Member("etc/.wh.gone", b""),
                Member("opt/.wh..wh..opq", b""),
                Member("opt/new", b"new"),
                Member("ro/inside", b"written into a 0555 folder"),
                Member("dev-null", kind="chr"),
                Member("etc/.wh.never-existed", b""),
            ),
        )

        assert (tree / "etc" / "keep").read_bytes() == b"keep"
        assert not (tree / "etc" / "gone").exists()
        assert sorted(p.name for p in (tree / "opt").iterdir()) == ["new"]
        assert (tree / "ro" / "inside").exists()
        assert not (tree / "dev-null").exists()

    def test_uncompressed_layers_are_read_too(self, tmp_path: Path) -> None:
        tree = self.unpack(tmp_path, layer(Member("plain", b"x"), compress=False))
        assert (tree / "plain").read_bytes() == b"x"

    def test_a_whiteout_removes_a_folder_and_a_symlink(self, tmp_path: Path) -> None:
        tree = self.unpack(
            tmp_path,
            layer(
                Member("d", kind="dir"),
                Member("d/f", b"f"),
                Member("link", kind="symlink", target="/etc"),
            ),
            layer(Member(".wh.d", b""), Member(".wh.link", b"")),
        )
        assert not (tree / "d").exists()
        assert not (tree / "link").is_symlink()

    @pytest.mark.parametrize(
        "evil",
        [
            [Member("../escape", b"x")],
            # A link may point anywhere -- inside the jail it resolves in the
            # jail's own namespace -- but nothing is ever written through it.
            [Member("link", kind="symlink", target="../../outside"), Member("link/x", b"x")],
            [Member("hard", kind="hardlink", target="../../outside")],
            [Member("abs", kind="symlink", target="/etc"), Member("abs/passwd", b"x")],
        ],
    )
    def test_writes_outside_the_tree_are_refused(self, tmp_path: Path, evil: list[Member]) -> None:
        with pytest.raises(Exception):  # noqa: B017, PT011 - tarfile's FilterError family
            self.unpack(tmp_path, layer(*evil))
        assert not (tmp_path / "escape").exists()
        assert not (tmp_path / "outside").exists()

    def test_an_opaque_whiteout_clears_only_its_own_folder(self, tmp_path: Path) -> None:
        tree = self.unpack(
            tmp_path,
            layer(Member("dir", kind="dir"), Member("dir/old", b"x"), Member("keep", b"k")),
            layer(Member("dir/.wh..wh..opq", b"")),
        )
        assert list((tree / "dir").iterdir()) == []
        assert (tree / "keep").exists()

    def test_an_opaque_whiteout_at_the_root_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(RootfsError, match="root"):
            self.unpack(tmp_path, layer(Member(".wh..wh..opq", b"")))

    def test_whiteouts_cannot_reach_through_a_symlink(self, tmp_path: Path) -> None:
        victim = tmp_path / "victim"
        victim.mkdir()
        (victim / "file").write_text("keep")

        with pytest.raises(RootfsError, match="outside"):
            self.unpack(
                tmp_path,
                layer(Member("door", kind="symlink", target=str(victim))),
                layer(Member("door/.wh.file", b"")),
            )
        again = tmp_path / "again"
        again.mkdir()
        # An opaque whiteout on a link clears nothing: the link is not a folder.
        self.unpack(
            again,
            layer(Member("door", kind="symlink", target=str(victim))),
            layer(Member("door/.wh..wh..opq", b"")),
        )
        assert (victim / "file").read_text() == "keep"

    def test_finish_tree_makes_mount_points_and_records_the_image(self, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        tree.mkdir()
        finish_tree(tree, {"Env": ["A=1", "NOEQUALS"], "WorkingDir": "/srv"})

        for name in ("workspace", "tmp", "proc", "dev"):
            assert (tree / name).is_dir()
        assert (tree / COMPLETE_MARKER).exists()

    def test_finish_tree_refuses_a_mount_point_that_is_a_link(self, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        tree.mkdir()
        (tree / "workspace").symlink_to("/")

        with pytest.raises(RootfsError, match="/workspace"):
            finish_tree(tree, {})


class TestImageReference:
    def test_parse(self) -> None:
        ref = ImageReference.parse("registry:5000/harborbox/sandbox-base:v3-7")
        assert (ref.registry, ref.repository, ref.reference) == (
            "registry:5000",
            "harborbox/sandbox-base",
            "v3-7",
        )
        assert ImageReference.parse("localhost/x").reference == "latest"
        assert ImageReference.parse("r.example.com/x@sha256:abc").reference == "sha256:abc"

    def test_an_image_with_no_registry_is_refused(self) -> None:
        with pytest.raises(RootfsError, match="no registry"):
            ImageReference.parse("harborbox-sandbox-base:v1")


def registry_client(registry: FakeRegistry, **overrides: object) -> RegistryClient:
    values: dict[str, object] = {
        "insecure": True,
        "username": "user",
        "password": "pass",
        "timeout_seconds": 5.0,
        "transport": registry.transport(),
    }
    values.update(overrides)
    return RegistryClient(**values)  # type: ignore[arg-type]


class TestRootfsCache:
    async def test_pulls_unpacks_and_reuses(self, tmp_path: Path) -> None:
        registry = FakeRegistry("harborbox/base", "v1", [layer(Member("hello", b"world"))])
        cache = RootfsCache(tmp_path, registry_client(registry))

        first = await cache.ensure("registry.test:5000/harborbox/base:v1")
        pulls = len(registry.requests)
        second = await cache.ensure("registry.test:5000/harborbox/base:v1")

        assert first == second
        assert (first.path / "hello").read_bytes() == b"world"
        assert first.env == {"PATH": "/usr/bin:/bin", "HOME": "/workspace"}
        assert first.workdir == "/workspace"
        # The second ensure only re-reads the manifest; no blob is fetched.
        assert not any("/blobs/" in path for path in registry.requests[pulls:])
        assert not list(tmp_path.glob(".unpack-*"))

    async def test_a_plain_manifest_and_a_bearer_token(self, tmp_path: Path) -> None:
        registry = FakeRegistry(
            "base", "v1", [layer(Member("a", b"a"))], use_index=False, token="t0k", config={}  # noqa: S106 - a fake registry's
        )
        cache = RootfsCache(tmp_path, registry_client(registry, insecure=False))

        rootfs = await cache.ensure("registry.test/base:v1")

        assert (rootfs.path / "a").exists()
        assert rootfs.env == {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        }
        assert rootfs.workdir is None

    async def test_registry_failures_are_rootfs_errors(self, tmp_path: Path) -> None:
        registry = FakeRegistry("base", "v1", [layer(Member("a", b"a"))])
        cache = RootfsCache(tmp_path, registry_client(registry))

        with pytest.raises(RootfsError, match="404"):
            await cache.ensure("registry.test/base:v2")
        with pytest.raises(RootfsError, match="404"):
            await cache.ensure("registry.test/other:v1")

    async def test_a_tampered_layer_is_refused(self, tmp_path: Path) -> None:
        registry = FakeRegistry("base", "v1", [layer(Member("a", b"a"))])
        for key in list(registry.blobs):
            if registry.blobs[key].startswith(b"\x1f\x8b"):
                registry.blobs[key] = layer(Member("evil", b"x"))
        cache = RootfsCache(tmp_path, registry_client(registry))

        with pytest.raises(RootfsError, match="did not match"):
            await cache.ensure("registry.test/base:v1")
        assert list(tmp_path.iterdir()) == []

    async def test_zstd_layers_are_refused(self, tmp_path: Path) -> None:
        registry = FakeRegistry(
            "base", "v1", [b"zstd"], layer_media_type="application/vnd.oci.image.layer.v1.tar+zstd"
        )
        with pytest.raises(RootfsError, match="zstd"):
            await RootfsCache(tmp_path, registry_client(registry)).ensure("registry.test/base:v1")

    async def test_an_index_without_this_platform_is_refused(self, tmp_path: Path) -> None:
        registry = FakeRegistry("base", "v1", [layer(Member("a", b"a"))])
        registry.index = (
            b'{"mediaType": "application/vnd.oci.image.index.v1+json", "manifests": []}'
        )

        with pytest.raises(RootfsError, match="no linux/"):
            await RootfsCache(tmp_path, registry_client(registry)).ensure("registry.test/base:v1")

    async def test_odd_registry_answers(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:  # noqa: PLR0911 - one per route
            path = request.url.path
            if path.endswith("/manifests/basic"):
                return httpx.Response(401, headers={"www-authenticate": 'Basic realm="r"'})
            if path.endswith("/manifests/norealm"):
                return httpx.Response(401, headers={"www-authenticate": "Bearer service=x"})
            if path.endswith("/manifests/badtoken"):
                return httpx.Response(
                    401, headers={"www-authenticate": 'Bearer realm="http://auth/t"'}
                )
            if path == "/t":
                return httpx.Response(200, json={"token": 7})
            if path.endswith("/manifests/noconfig"):
                return httpx.Response(200, json={"layers": []})
            if path.endswith("/manifests/loop"):
                return httpx.Response(
                    200,
                    json={
                        "manifests": [
                            {"digest": "sha256:" + "1" * 64, "platform": {"architecture": _arch()}}
                        ]
                    },
                )
            if path.endswith("/manifests/sha256:" + "1" * 64):
                return httpx.Response(200, json={"manifests": []})
            return httpx.Response(404)

        client = RegistryClient(
            insecure=True,
            username=None,
            password=None,
            timeout_seconds=5,
            transport=httpx.MockTransport(handler),
        )
        cache = RootfsCache(tmp_path, client)
        for tag in ("basic", "norealm", "badtoken"):
            with pytest.raises(RootfsError, match="401"):
                await cache.ensure(f"registry.test/x:{tag}")
        with pytest.raises(RootfsError, match="no config"):
            await cache.ensure("registry.test/x:noconfig")
        with pytest.raises(RootfsError, match="no linux"):
            await cache.ensure("registry.test/x:loop")
        await client.close()


def _arch() -> str:
    from harborbox.jail.rootfs import host_architecture  # noqa: PLC0415

    return host_architecture()


def test_paths_are_posix() -> None:
    # The whiteout logic works on the archive's own names, which are POSIX.
    assert PurePosixPath("a/.wh.b").name == ".wh.b"
