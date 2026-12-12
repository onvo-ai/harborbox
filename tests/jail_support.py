"""Shared pieces for the jail runtime's tests: a fake registry and layers."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable

from harborbox.jail.egress import EgressPolicy
from harborbox.jail.rootfs import give_tree

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"


def digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


@dataclass
class Member:
    """One tar entry: a file (`content`), folder, symlink or hard link."""

    name: str
    content: bytes | None = None
    kind: str = "file"
    target: str = ""
    mode: int = 0o644


def layer(*members: Member, compress: bool = True) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for member in members:
            info = tarfile.TarInfo(member.name)
            info.mode = member.mode
            if member.kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = member.mode if member.mode != 0o644 else 0o755  # noqa: PLR2004
                archive.addfile(info)
            elif member.kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = member.target
                archive.addfile(info)
            elif member.kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = member.target
                archive.addfile(info)
            elif member.kind == "chr":
                info.type = tarfile.CHRTYPE
                archive.addfile(info)
            else:
                data = member.content or b""
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    raw = buffer.getvalue()
    return gzip.compress(raw) if compress else raw


@dataclass
class FakeRegistry:
    """A registry serving one repository, optionally behind a bearer token."""

    repository: str
    tag: str
    layers: list[bytes]
    config: dict[str, Any] = field(
        default_factory=lambda: {
            "config": {"Env": ["PATH=/usr/bin:/bin", "HOME=/workspace"], "WorkingDir": "/workspace"}
        }
    )
    use_index: bool = True
    token: str | None = None
    layer_media_type: str = OCI_LAYER
    requests: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        config = json.dumps(self.config).encode()
        self.blobs[digest(config)] = config
        layer_entries = []
        for content in self.layers:
            self.blobs[digest(content)] = content
            layer_entries.append(
                {
                    "mediaType": self.layer_media_type,
                    "digest": digest(content),
                    "size": len(content),
                }
            )
        self.manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": OCI_MANIFEST,
                "config": {"digest": digest(config), "size": len(config)},
                "layers": layer_entries,
            }
        ).encode()
        from harborbox.jail.rootfs import host_architecture  # noqa: PLC0415

        self.index = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": OCI_INDEX,
                "manifests": [
                    {
                        "digest": "sha256:" + "0" * 64,
                        "platform": {"os": "linux", "architecture": "s390x"},
                    },
                    {
                        "digest": digest(self.manifest),
                        "platform": {"os": "linux", "architecture": host_architecture()},
                    },
                ],
            }
        ).encode()

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911 - one per route
        self.requests.append(request.url.path)
        if request.url.path == "/token":
            return httpx.Response(200, json={"token": self.token})
        if self.token and request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(
                401,
                headers={
                    "www-authenticate": 'Bearer realm="http://auth.test/token",service="registry"'
                },
            )
        prefix = f"/v2/{self.repository}/"
        path = request.url.path
        if path == f"{prefix}manifests/{self.tag}":
            if self.use_index:
                return httpx.Response(200, content=self.index, headers={"content-type": OCI_INDEX})
            return self._manifest()
        if path == f"{prefix}manifests/{digest(self.manifest)}":
            return self._manifest()
        if path.startswith(f"{prefix}blobs/"):
            blob = self.blobs.get(path.rsplit("/", 1)[1])
            if blob is not None:
                return httpx.Response(200, content=blob)
        return httpx.Response(404)

    def _manifest(self) -> httpx.Response:
        return httpx.Response(
            200,
            content=self.manifest,
            headers={"content-type": OCI_MANIFEST, "docker-content-digest": digest(self.manifest)},
        )


def bwrap_works() -> bool:
    """Whether this host can make an unprivileged bubblewrap jail at all."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return False
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv
            [
                bwrap,
                "--unshare-all",
                "--unshare-user",
                "--disable-userns",
                "--ro-bind",
                "/",
                "/",
                "true",
            ],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def host_backed_layer() -> bytes:
    """Return a layer for a merged-/usr image whose `/usr` the tests bind from the host."""
    return layer(
        Member("usr", kind="dir"),
        Member("etc", kind="dir"),
        Member("etc/hostname", b"sandbox\n"),
        Member("bin", kind="symlink", target="usr/bin"),
        Member("lib", kind="symlink", target="usr/lib"),
        Member("lib64", kind="symlink", target="usr/lib64"),
        Member("sbin", kind="symlink", target="usr/sbin"),
        Member("workspace", kind="dir"),
    )


def host_usr() -> tuple[tuple[Path, str], ...]:
    return ((Path("/usr"), "/usr"),)


class CopyMounter:
    """Stands in for the overlay mount where the tests cannot mount (not root).

    "Mounting" copies the image into the mount point the first time, so a
    sandbox's writes outside its folders land in its own copy and last across
    commands, as they do on an overlay.
    """

    def __init__(self) -> None:
        self.mounted: set[Path] = set()
        self.calls: list[tuple[str, Path]] = []

    def is_mounted(self, target: Path) -> bool:
        return target in self.mounted

    def mount(self, *, lower: Path, upper: Path, work: Path, target: Path) -> None:  # noqa: ARG002
        self.calls.append(("mount", target))
        if not any(target.iterdir()):
            shutil.copytree(lower, target, symlinks=True, dirs_exist_ok=True)
            if os.geteuid() == 0:
                # A copy belongs to whoever made it; an overlay keeps the image's owners.
                owner = lower.stat()
                give_tree(target, owner.st_uid, owner.st_gid)
        self.mounted.add(target)

    def unmount(self, target: Path) -> None:
        self.calls.append(("unmount", target))
        self.mounted.discard(target)


def overlay_mounts_work(scratch: Path) -> bool:
    """Whether these tests may make real overlay mounts: root, and a kernel that allows it."""
    if os.geteuid() != 0 or shutil.which("mount") is None:
        return False
    parts = [scratch / name for name in ("lower", "upper", "work", "merged")]
    for part in parts:
        part.mkdir(parents=True, exist_ok=True)
    lower, upper, work, merged = parts
    options = f"lowerdir={lower},upperdir={upper},workdir={work},redirect_dir=on"
    result = subprocess.run(  # noqa: S603 - fixed argv
        ["mount", "-t", "overlay", "overlay", "-o", options, str(merged)],  # noqa: S607
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return False
    subprocess.run(["umount", str(merged)], check=False)  # noqa: S603, S607
    return True


def open_to_the_jail_account(path: Path) -> None:
    """Let an unprivileged account reach `path`, which pytest made under a 0700 folder."""
    for folder in (path, *path.parents):
        if folder == Path("/"):
            break
        folder.chmod(folder.stat().st_mode | 0o011)


# -- egress -------------------------------------------------------------------


class Upstream:
    """A tiny server that records what it was sent and answers in kind."""

    def __init__(self) -> None:
        self.received: list[bytes] = []
        self.server: asyncio.Server | None = None

    @property
    def port(self) -> int:
        assert self.server is not None
        return int(self.server.sockets[0].getsockname()[1])

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        self.received.append(head)
        if head.startswith(b"PING"):
            # A tunnelled protocol: answer each line until the client goes.
            writer.write(b"PONG\n")
            while line := await reader.readline():
                writer.write(line.upper())
                await writer.drain()
        else:
            body = b"hello from upstream"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                % (len(body), body)
            )
            await writer.drain()
        writer.close()


def names(table: dict[str, list[str]]) -> Callable[[str, int], Awaitable[list[str]]]:
    async def resolve(host: str, port: int) -> list[str]:  # noqa: ARG001 - as the real one
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return table[host]

    return resolve


def local_policy(port: int, **changes: object) -> EgressPolicy:
    values: dict[str, object] = {
        "ports": frozenset({port}),
        "resolve": names({"allowed.test": ["127.0.0.1"], "inside.test": ["127.0.0.1"]}),
        "address_ok": lambda _address: True,
        "connect_timeout": 2.0,
    }
    values.update(changes)
    return EgressPolicy(**values)  # type: ignore[arg-type]
