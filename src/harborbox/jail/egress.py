"""The only way out of a jail: an HTTP proxy that lets through an allow list.

A jail's network namespace holds nothing but loopback, and on its
127.0.0.1:`port` listens a socket that Harborbox itself opened there (see
`harborbox.jail.netns`). The jail's commands get `HTTP_PROXY` and
`HTTPS_PROXY` pointing at it; apt, npm, pip, uv and curl all honour those.
There is no other route out, so a tool that ignores proxy settings simply has
no network.

Each connection is one request:

- `CONNECT host:port` (HTTPS and anything else tunnelled): if the host is
  allowed, a tunnel; TLS stays end to end, so the proxy never sees content.
- `GET http://host/path` and the other methods with an absolute `http://`
  URL (apt's default mirrors): the request is sent on in origin form with
  `Connection: close`, and the two sides are joined until either closes.

A host is allowed when it matches a pattern: an exact name, or `*.example.com`
for any name under example.com (not example.com itself). Only the allowed
ports are dialled (80 and 443). The name is resolved here, never in the jail,
and every address it resolves to must be a public one: private, loopback,
link-local (cloud metadata), multicast and reserved ranges are refused, so an
allowed name cannot be pointed at the inside. The proxy dials the address it
checked, so the name cannot change between the check and the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

logger = logging.getLogger(__name__)

# Package mirrors and registries: what `apt-get`, `npm install`, `pip install`
# and `uv` need by default. A deployment or a sandbox adds the rest.
DEFAULT_ALLOW = (
    "deb.debian.org",
    "security.debian.org",
    "archive.ubuntu.com",
    "*.archive.ubuntu.com",
    "security.ubuntu.com",
    "ports.ubuntu.com",
    "registry.npmjs.org",
    "pypi.org",
    "files.pythonhosted.org",
)

_PATTERN = re.compile(r"^(\*\.)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9-]{1,63}$")
_HEAD_LIMIT = 16 * 1024
_HEAD_TIMEOUT = 30.0
_IDLE_TIMEOUT = 600.0
_CHUNK = 64 * 1024


def valid_pattern(pattern: str) -> bool:
    """Whether `pattern` is a host name, or `*.` and a host name."""
    return bool(_PATTERN.fullmatch(pattern.strip().lower()))


def parse_allow(text: str) -> tuple[str, ...]:
    """Split a comma-separated allow list, dropping blanks and invalid patterns."""
    patterns = (part.strip().lower() for part in text.split(","))
    return tuple(pattern for pattern in patterns if pattern and valid_pattern(pattern))


def host_allowed(host: str, allow: Iterable[str]) -> bool:
    name = host.strip().lower().rstrip(".")
    if not name:
        return False
    for pattern in allow:
        if pattern.startswith("*."):
            if name.endswith(pattern[1:]):
                return True
        elif name == pattern:
            return True
    return False


def public_address(address: str) -> bool:
    """Whether `address` is on the public internet."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class EgressRefusedError(Exception):
    """A request the proxy will not carry; the message is shown to the caller."""

    def __init__(self, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class EgressPolicy:
    """What the proxy may dial. The defaults are production's; tests swap them."""

    ports: frozenset[int] = frozenset({80, 443})
    resolve: Callable[[str, int], Awaitable[list[str]]] = _resolve
    address_ok: Callable[[str], bool] = public_address
    connect_timeout: float = 15.0
    refused: list[str] = field(default_factory=list)

    async def open(
        self, host: str, port: int, allow: Iterable[str]
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if not host_allowed(host, allow):
            message = f"{host} is not on this sandbox's allow list"
            raise EgressRefusedError(message)
        if port not in self.ports:
            message = f"port {port} is not allowed"
            raise EgressRefusedError(message)
        try:
            addresses = await self.resolve(host, port)
        except OSError as exc:
            message = f"cannot resolve {host}"
            raise EgressRefusedError(message, 502) from exc
        if not addresses:
            message = f"cannot resolve {host}"
            raise EgressRefusedError(message, 502)
        if not all(self.address_ok(address) for address in addresses):
            # One private answer is enough to refuse: a name that resolves
            # to the inside is someone pointing an allowed name at it.
            message = f"{host} resolves to an address that is not public"
            raise EgressRefusedError(message)
        last: OSError | None = None
        for address in addresses:
            try:
                async with asyncio.timeout(self.connect_timeout):
                    return await asyncio.open_connection(address, port)
            except OSError as exc:  # TimeoutError included
                last = exc
        message = f"cannot reach {host}:{port}: {last}"
        raise EgressRefusedError(message, 502)


async def serve_connection(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    allow: Iterable[str],
    policy: EgressPolicy,
) -> None:
    """Carry one proxied request from a jail, or refuse it."""
    allow = tuple(allow)
    upstream: asyncio.StreamWriter | None = None
    try:
        try:
            async with asyncio.timeout(_HEAD_TIMEOUT):
                head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            return
        if len(head) > _HEAD_LIMIT:
            message = "request head too large"
            await _refuse(writer, EgressRefusedError(message, 431))
            return
        try:
            method, target, rest = _request(head)
            if method == "CONNECT":
                host, port = _authority(target, default_port=443)
                up_reader, upstream = await policy.open(host, port, allow)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                host, port, path = _absolute(target)
                up_reader, upstream = await policy.open(host, port, allow)
                authority = host if port == 80 else f"{host}:{port}"  # noqa: PLR2004 - http's own
                upstream.write(_rewritten(method, path, authority, rest))
                await upstream.drain()
        except EgressRefusedError as exc:
            policy.refused.append(str(exc))
            logger.info("egress refused: %s", exc)
            await _refuse(writer, exc)
            return
        # A request body, if any, is still in `reader`; the join carries it.
        await _join(reader, writer, up_reader, upstream)
    finally:
        for stream in (upstream, writer):
            if stream is not None:
                stream.close()
                with contextlib.suppress(OSError, ConnectionError):
                    await stream.wait_closed()


def _request(head: bytes) -> tuple[str, str, list[bytes]]:
    lines = head[:-4].split(b"\r\n")
    parts = lines[0].decode("latin-1").split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):  # noqa: PLR2004 - method, target, version
        message = "not an HTTP/1 proxy request"
        raise EgressRefusedError(message, 400)
    return parts[0].upper(), parts[1], lines[1:]


def _authority(target: str, *, default_port: int) -> tuple[str, int]:
    host, _, port = target.rpartition(":")
    if not host:
        host, port = target, str(default_port)
    host = host.strip("[]")
    if not port.isdigit():
        message = f"bad port in {target!r}"
        raise EgressRefusedError(message, 400)
    return host, int(port)


def _absolute(target: str) -> tuple[str, int, str]:
    parts = urlsplit(target)
    if parts.scheme != "http" or not parts.hostname:
        message = "only http:// URLs and CONNECT are proxied"
        raise EgressRefusedError(message, 400)
    try:
        port = parts.port or 80
    except ValueError as exc:
        message = f"bad port in {target!r}"
        raise EgressRefusedError(message, 400) from exc
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return parts.hostname, port, path


# Dropped on the way: hop-by-hop headers, and `Host`, which is set from the
# URL so a request cannot name one site and ask the server for another.
_DROPPED = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-connection",
        b"proxy-authorization",
        b"te",
        b"upgrade",
        b"host",
    }
)


def _rewritten(method: str, path: str, authority: str, headers: list[bytes]) -> bytes:
    kept = [
        line for line in headers if line and line.split(b":", 1)[0].strip().lower() not in _DROPPED
    ]
    lines = [
        f"{method} {path} HTTP/1.1".encode(),
        f"Host: {authority}".encode("latin-1"),
        *kept,
        b"Connection: close",
    ]
    return b"\r\n".join(lines) + b"\r\n\r\n"


async def _refuse(writer: asyncio.StreamWriter, exc: EgressRefusedError) -> None:
    reason = {400: "Bad Request", 403: "Forbidden", 431: "Too Large", 502: "Bad Gateway"}
    body = f"harborbox egress: {exc}\n".encode()
    writer.write(
        f"HTTP/1.1 {exc.status} {reason.get(exc.status, 'Refused')}\r\n"
        f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n".encode()
        + body
    )
    with contextlib.suppress(OSError, ConnectionError):
        await writer.drain()


async def _join(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    up_reader: asyncio.StreamReader,
    up_writer: asyncio.StreamWriter,
) -> None:
    async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            while True:
                async with asyncio.timeout(_IDLE_TIMEOUT):
                    chunk = await source.read(_CHUNK)
                if not chunk:
                    break
                sink.write(chunk)
                await sink.drain()
            if sink.can_write_eof():
                sink.write_eof()
        except OSError:  # a reset or the idle timeout
            sink.close()

    await asyncio.gather(pump(client_reader, up_writer), pump(up_reader, client_writer))
