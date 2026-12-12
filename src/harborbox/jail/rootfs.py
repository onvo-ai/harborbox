"""Template images, unpacked once into a root every sandbox shares read-only.

The template builder already pushes each template's image to a registry.
This pulls it over the registry's own HTTP API (no Docker daemon involved),
applies its layers in order into a folder named for the manifest's digest,
and keeps the image's `Env` and `WorkingDir` beside it. Every sandbox made
from that template then uses the same folder as the read-only lower layer of
its own system (`harborbox.jail.overlay`), so a hundred sandboxes cost one
copy of the image on disk plus whatever each one changed.

Unpacking is the part that handles hostile input -- a caller's Dockerfile
decides what is in the layers -- so it refuses anything that would write
outside the folder: absolute or `..` paths, links that point out, writes
through a symlink to outside, device files. It leans on `tarfile`'s own
`tar` filter for the path checks and adds the image-specific parts the
standard library does not know about: OCI whiteouts and opaque directories.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import platform
import shutil
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Iterator

INDEX_TYPES = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)
MANIFEST_TYPES = frozenset(
    {
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    }
)
ACCEPT = ", ".join(sorted(INDEX_TYPES | MANIFEST_TYPES))
WHITEOUT_PREFIX = ".wh."
OPAQUE_WHITEOUT = ".wh..wh..opq"
# Folders every jail mounts something over. They must exist in the image,
# because the root is bound read-only and bubblewrap cannot create them.
MOUNT_POINTS = ("workspace", "tmp", "proc", "dev")
COMPLETE_MARKER = ".harborbox-complete"
IMAGE_CONFIG = ".harborbox-image.json"
APT_SETTINGS = "99harborbox-sandbox"
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class RootfsError(RuntimeError):
    """An image could not be pulled or safely unpacked."""


@dataclass(frozen=True)
class Rootfs:
    path: Path
    env: dict[str, str] = field(default_factory=dict)
    workdir: str | None = None


@dataclass(frozen=True)
class ImageReference:
    """`registry/repository:tag`, split the way the registry API wants it."""

    registry: str
    repository: str
    reference: str

    @classmethod
    def parse(cls, image: str) -> ImageReference:
        name, _, digest = image.partition("@")
        if not digest:
            slash = name.rfind("/")
            colon = name.rfind(":")
            if colon > slash:
                name, digest = name[:colon], name[colon + 1 :]
            else:
                digest = "latest"
        registry, _, repository = name.partition("/")
        if not repository or not ("." in registry or ":" in registry or registry == "localhost"):
            message = (
                f"{image} names no registry; the jail runtime pulls template images "
                f"from the registry the template builder pushes to"
            )
            raise RootfsError(message)
        return cls(registry=registry, repository=repository, reference=digest)


class RegistryClient:
    """Just enough of the OCI distribution API to fetch one image."""

    def __init__(
        self,
        *,
        insecure: bool,
        username: str | None,
        password: str | None,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._scheme = "http" if insecure else "https"
        self._auth = (username, password) if username and password else None
        self._client = httpx.AsyncClient(
            timeout=timeout_seconds, transport=transport, follow_redirects=True
        )
        self._tokens: dict[str, str] = {}

    async def close(self) -> None:
        await self._client.aclose()

    def _url(self, ref: ImageReference, kind: str, reference: str) -> str:
        return f"{self._scheme}://{ref.registry}/v2/{ref.repository}/{kind}/{reference}"

    async def _get(
        self, ref: ImageReference, url: str, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        headers = dict(headers or {})
        token = self._tokens.get(ref.repository)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = await self._client.get(url, headers=headers, auth=None if token else self._auth)
        if response.status_code == httpx.codes.UNAUTHORIZED:
            token = await self._token(ref, response.headers.get("www-authenticate", ""))
            if token:
                headers["Authorization"] = f"Bearer {token}"
                response = await self._client.get(url, headers=headers)
        if response.status_code != httpx.codes.OK:
            message = f"registry answered {response.status_code} for {url}"
            raise RootfsError(message)
        return response

    async def _token(self, ref: ImageReference, challenge: str) -> str | None:
        """Follow a `Bearer realm=...` challenge, as token-auth registries ask."""
        scheme, _, params = challenge.partition(" ")
        if scheme.lower() != "bearer":
            return None
        fields = dict(part.split("=", 1) for part in params.split(",") if "=" in part)
        fields = {key.strip(): value.strip().strip('"') for key, value in fields.items()}
        realm = fields.pop("realm", None)
        if not realm:
            return None
        fields.setdefault("scope", f"repository:{ref.repository}:pull")
        response = await self._client.get(realm, params=fields, auth=self._auth)
        if response.status_code != httpx.codes.OK:
            return None
        body = response.json()
        token = body.get("token") or body.get("access_token")
        if isinstance(token, str):
            self._tokens[ref.repository] = token
            return token
        return None

    async def manifest(self, ref: ImageReference) -> tuple[str, dict[str, Any]]:
        """Return the digest and body of the manifest for this host's platform."""
        reference = ref.reference
        for _ in range(2):
            response = await self._get(
                ref, self._url(ref, "manifests", reference), {"Accept": ACCEPT}
            )
            body = response.json()
            digest = response.headers.get("docker-content-digest") or (
                "sha256:" + hashlib.sha256(response.content).hexdigest()
            )
            media_type = body.get("mediaType") or response.headers.get("content-type", "")
            if media_type.split(";")[0] not in INDEX_TYPES and "manifests" not in body:
                return digest, body
            reference = _pick_platform(body)
        message = f"{ref.repository}: an image index pointed at another index"
        raise RootfsError(message)

    async def blob_json(self, ref: ImageReference, digest: str) -> dict[str, Any]:
        response = await self._get(ref, self._url(ref, "blobs", digest))
        _verify(digest, response.content)
        body = response.json()
        if not isinstance(body, dict):
            message = f"{digest} is not a JSON object"
            raise RootfsError(message)
        return body

    async def blob_to_file(self, ref: ImageReference, digest: str, target: Path) -> None:
        url = self._url(ref, "blobs", digest)
        headers: dict[str, str] = {}
        token = self._tokens.get(ref.repository)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        algorithm, _, expected = digest.partition(":")
        if algorithm != "sha256":
            message = f"unsupported digest {digest}"
            raise RootfsError(message)
        hasher = hashlib.sha256()
        async with self._client.stream(
            "GET", url, headers=headers, auth=None if token else self._auth
        ) as response:
            if response.status_code != httpx.codes.OK:
                message = f"registry answered {response.status_code} for {url}"
                raise RootfsError(message)
            with target.open("wb") as handle:
                async for chunk in response.aiter_bytes():
                    hasher.update(chunk)
                    handle.write(chunk)
        if hasher.hexdigest() != expected:
            message = f"layer {digest} did not match its digest"
            raise RootfsError(message)


def _verify(digest: str, content: bytes) -> None:
    algorithm, _, expected = digest.partition(":")
    if algorithm != "sha256" or hashlib.sha256(content).hexdigest() != expected:
        message = f"blob did not match its digest {digest}"
        raise RootfsError(message)


def host_architecture() -> str:
    machine = platform.machine().lower()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)


def _pick_platform(index: dict[str, Any]) -> str:
    wanted = host_architecture()
    for entry in index.get("manifests", []):
        entry_platform = entry.get("platform") or {}
        if (
            entry_platform.get("os", "linux") == "linux"
            and entry_platform.get("architecture") == wanted
        ):
            return str(entry["digest"])
    message = f"the image has no linux/{wanted} variant"
    raise RootfsError(message)


class RootfsCache:
    """Unpacked images under `root`, one folder per manifest digest."""

    def __init__(
        self,
        root: Path,
        registry: RegistryClient,
        *,
        owner: tuple[int, int] | None = None,
    ) -> None:
        """`owner` is the host uid and gid the jails run as, when Harborbox is root.

        The unpacked image is handed to that account whole, so it is root
        inside a jail and can change any file of its own system (the changes
        land in the sandbox's overlay, never here). Who owned what inside the
        image is flattened: a jail maps that one account and no other.
        """
        self.root = root
        self.registry = registry
        self.owner = owner
        self._locks: dict[str, asyncio.Lock] = {}

    async def ensure(self, image: str) -> Rootfs:
        ref = ImageReference.parse(image)
        digest, manifest = await self.registry.manifest(ref)
        name = digest.replace(":", "-")
        if self.owner is not None:
            name = f"{name}-u{self.owner[0]}"
        target = self.root / name
        lock = self._locks.setdefault(name, asyncio.Lock())
        async with lock:
            if not (target / COMPLETE_MARKER).exists():
                await self._unpack(ref, manifest, target)
        return load_rootfs(target)

    async def _unpack(self, ref: ImageReference, manifest: dict[str, Any], target: Path) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        config_digest = manifest.get("config", {}).get("digest")
        if not isinstance(config_digest, str):
            message = f"{ref.repository}: manifest has no config"
            raise RootfsError(message)
        config = (await self.registry.blob_json(ref, config_digest)).get("config") or {}
        staging = Path(tempfile.mkdtemp(prefix=".unpack-", dir=self.root))
        try:
            tree = staging / "rootfs"
            tree.mkdir()
            for layer in manifest.get("layers", []):
                media_type = str(layer.get("mediaType", ""))
                if "zstd" in media_type:
                    message = (
                        f"{ref.repository}: zstd layers are not supported; build "
                        f"with gzip compression"
                    )
                    raise RootfsError(message)
                blob = staging / "layer"
                await self.registry.blob_to_file(ref, str(layer["digest"]), blob)
                await asyncio.to_thread(apply_layer, blob, tree)
                blob.unlink()
            await asyncio.to_thread(finish_tree, tree, config)
            if self.owner is not None:
                await asyncio.to_thread(give_tree, tree, *self.owner)
            # Atomic: a crash leaves a staging folder, never a half-made root.
            if not target.exists():
                tree.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def load_rootfs(target: Path) -> Rootfs:
    config = json.loads((target / IMAGE_CONFIG).read_text())
    return Rootfs(
        path=target,
        env=dict(config.get("env", {})),
        workdir=config.get("workdir") or None,
    )


def finish_tree(tree: Path, config: dict[str, Any]) -> None:
    """Make the mount points, record the image's settings, mark it done."""
    for name in MOUNT_POINTS:
        path = tree / name
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            message = f"/{name} in the image is not a folder"
            raise RootfsError(message)
        path.mkdir(exist_ok=True)
    env: dict[str, str] = {}
    for item in config.get("Env") or []:
        key, sep, value = str(item).partition("=")
        if sep:
            env[key] = value
    env.setdefault("PATH", DEFAULT_PATH)
    _settle_apt(tree)
    (tree / IMAGE_CONFIG).write_text(
        json.dumps({"env": env, "workdir": config.get("WorkingDir") or None})
    )
    (tree / COMPLETE_MARKER).write_text("")


def _settle_apt(tree: Path) -> None:
    """Let apt download as root: it drops to `_apt` first, which a jail cannot map.

    The image is untrusted, so the path is checked folder by folder: a
    symlink anywhere on it (an `/etc` pointing at the host's) means no write.
    """
    folder = tree
    for part in ("etc", "apt", "apt.conf.d"):
        folder /= part
        if folder.is_symlink() or not folder.is_dir():
            return
    target = folder / APT_SETTINGS
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(target, flags, 0o644)
    except OSError:
        return
    with os.fdopen(fd, "w") as handle:
        handle.write('APT::Sandbox::User "root";\n')


def give_tree(tree: Path, uid: int, gid: int) -> None:
    """Hand every entry of `tree` to `uid`:`gid`, never following a symlink."""
    os.lchown(tree, uid, gid)
    for folder, folders, files in os.walk(tree):
        for name in (*folders, *files):
            os.lchown(os.path.join(folder, name), uid, gid)  # noqa: PTH118 - lchown takes a str


def apply_layer(blob: Path, tree: Path) -> None:
    """Apply one layer tarball (gzip or plain) on top of `tree`."""
    with tarfile.open(blob, mode="r:*") as archive:
        members = archive.getmembers()
        # Whiteouts remove what lower layers put there, so they go first:
        # anything this same layer writes at that path is kept.
        for member in members:
            path = PurePosixPath(member.name.lstrip("/"))
            if path.name == OPAQUE_WHITEOUT:
                _clear_folder(tree, path.parent)
            elif path.name.startswith(WHITEOUT_PREFIX):
                _remove(tree, path.parent / path.name[len(WHITEOUT_PREFIX) :])
        # S202: every member goes through `_regular` and the `tar` filter.
        archive.extractall(tree, members=_regular(members), filter=_owner_writable)  # noqa: S202


def _regular(members: list[tarfile.TarInfo]) -> Iterator[tarfile.TarInfo]:
    for member in members:
        name = PurePosixPath(member.name).name
        if name.startswith(WHITEOUT_PREFIX):
            continue
        # A device file in the image would be a door to the host's device;
        # the jail mounts its own `/dev`, so nothing is lost.
        if member.ischr() or member.isblk() or member.isfifo():
            continue
        yield member


def _owner_writable(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """`tarfile`'s `tar` filter, keeping folders writable while unpacking.

    A folder an image makes read-only (0555) would otherwise stop the next
    layer writing into it. The finished tree is bound read-only, so this
    loosens nothing a sandbox can use.
    """
    filtered = tarfile.tar_filter(member, dest)
    if filtered is not None and filtered.isdir() and filtered.mode is not None:
        filtered = filtered.replace(mode=filtered.mode | 0o700, deep=False)
    return filtered


def _inside(tree: Path, relative: PurePosixPath) -> Path | None:
    """Return the path `relative` names under `tree`, or None if it escapes."""
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return None
    candidate = tree.joinpath(*relative.parts)
    parent = Path(os.path.realpath(candidate.parent))
    root = Path(os.path.realpath(tree))
    if parent != root and root not in parent.parents:
        return None
    return parent / candidate.name


def _remove(tree: Path, relative: PurePosixPath) -> None:
    path = _inside(tree, relative)
    if path is None:
        message = f"whiteout for {relative} points outside the image"
        raise RootfsError(message)
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


def _clear_folder(tree: Path, relative: PurePosixPath) -> None:
    if not relative.parts:
        message = "an opaque whiteout cannot clear the image root"
        raise RootfsError(message)
    path = _inside(tree, relative)
    if path is None:
        message = f"opaque whiteout for {relative} points outside the image"
        raise RootfsError(message)
    if path.is_symlink() or not path.is_dir():
        return
    for entry in path.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
