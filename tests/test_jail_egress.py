"""The egress proxy and the network namespace it listens in.

The proxy tests run anywhere: a local upstream stands for the internet, with
the address check relaxed so it may be dialled on 127.0.0.1. The namespace
tests need root, as the runtime does.
"""

from __future__ import annotations

import asyncio
import functools
import os
import socket
import subprocess
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from jail_support import Upstream, local_policy, names

from harborbox.jail.egress import (
    DEFAULT_ALLOW,
    EgressPolicy,
    EgressRefusedError,
    host_allowed,
    parse_allow,
    public_address,
    serve_connection,
    valid_pattern,
)
from harborbox.jail.netns import NamespaceNetworks, NetnsError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="network namespaces need root")


class TestAllowList:
    @pytest.mark.parametrize(
        ("host", "allowed"),
        [
            ("deb.debian.org", True),
            ("DEB.Debian.org.", True),
            ("us.archive.ubuntu.com", True),
            ("a.b.archive.ubuntu.com", True),
            ("archive.ubuntu.com", True),
            ("evil-archive.ubuntu.com", False),
            ("debian.org", False),
            ("deb.debian.org.evil.com", False),
            ("", False),
            ("127.0.0.1", False),
        ],
    )
    def test_default_hosts(self, host: str, allowed: bool) -> None:  # noqa: FBT001
        assert host_allowed(host, DEFAULT_ALLOW) is allowed

    def test_a_wildcard_does_not_cover_its_own_apex(self) -> None:
        assert host_allowed("api.example.com", ["*.example.com"])
        assert not host_allowed("example.com", ["*.example.com"])

    def test_patterns(self) -> None:
        assert valid_pattern("github.com")
        assert valid_pattern("*.githubusercontent.com")
        for bad in ("", "*", "*.", "http://x.com", "x.com/path", "a b.com", "*.*.com", "x.com:443"):
            assert not valid_pattern(bad), bad

    def test_parse_drops_blanks_and_bad_patterns(self) -> None:
        assert parse_allow(" GitHub.com, ,*.npmjs.org,not a host,") == (
            "github.com",
            "*.npmjs.org",
        )
        assert parse_allow("") == ()

    @pytest.mark.parametrize(
        ("address", "public"),
        [
            ("8.8.8.8", True),
            ("2606:4700:4700::1111", True),
            ("10.0.0.1", False),
            ("172.16.5.4", False),
            ("192.168.1.1", False),
            ("127.0.0.1", False),
            ("169.254.169.254", False),
            ("100.64.0.1", False),
            ("0.0.0.0", False),  # noqa: S104 - an address under test
            ("224.0.0.1", False),
            ("::1", False),
            ("fd00::1", False),
            ("fe80::1", False),
            ("::ffff:10.0.0.1", False),
            ("::ffff:8.8.8.8", True),
            ("not an address", False),
        ],
    )
    def test_public_addresses(self, address: str, public: bool) -> None:  # noqa: FBT001
        assert public_address(address) is public


# -- the proxy, against a local upstream ---------------------------------------


@pytest.fixture
async def upstream() -> AsyncIterator[Upstream]:
    up = Upstream()
    up.server = await asyncio.start_server(up.handle, "127.0.0.1", 0)
    try:
        yield up
    finally:
        up.server.close()


async def proxy_for(policy: EgressPolicy, allow: tuple[str, ...]) -> asyncio.Server:
    handler = functools.partial(serve_connection, allow=allow, policy=policy)
    return await asyncio.start_server(handler, "127.0.0.1", 0)


async def exchange(server: asyncio.Server, request: bytes) -> bytes:
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request)
    writer.write_eof()
    await writer.drain()
    async with asyncio.timeout(5):
        answer = await reader.read()
    writer.close()
    return answer


class TestProxy:
    async def test_connect_to_an_allowed_host_is_a_tunnel(self, upstream: Upstream) -> None:
        policy = local_policy(upstream.port)
        proxy = await proxy_for(policy, ("allowed.test",))
        port = proxy.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(f"CONNECT allowed.test:{upstream.port} HTTP/1.1\r\n\r\n".encode())
        async with asyncio.timeout(5):
            assert await reader.readuntil(b"\r\n\r\n") == (
                b"HTTP/1.1 200 Connection Established\r\n\r\n"
            )
            writer.write(b"PING\r\n\r\nshout\n")
            assert await reader.readline() == b"PONG\n"
            assert await reader.readline() == b"SHOUT\n"
        writer.close()
        proxy.close()
        assert policy.refused == []

    async def test_plain_http_is_sent_on_in_origin_form(self, upstream: Upstream) -> None:
        proxy = await proxy_for(local_policy(upstream.port), ("allowed.test",))
        answer = await exchange(
            proxy,
            f"GET http://allowed.test:{upstream.port}/debian/dists?x=1 HTTP/1.1\r\n"
            "Host: internal.test\r\nProxy-Connection: keep-alive\r\n"
            "Proxy-Authorization: Basic c2VjcmV0\r\nUser-Agent: apt\r\n\r\n".encode(),
        )
        proxy.close()
        assert answer.startswith(b"HTTP/1.1 200 OK")
        assert answer.endswith(b"hello from upstream")
        sent = upstream.received[0].decode()
        assert sent.startswith("GET /debian/dists?x=1 HTTP/1.1\r\n")
        assert f"Host: allowed.test:{upstream.port}\r\n" in sent
        assert "internal.test" not in sent
        assert "User-Agent: apt" in sent
        assert "Connection: close" in sent
        assert "Proxy-" not in sent

    @pytest.mark.parametrize(
        ("request_line", "status", "reason"),
        [
            ("CONNECT elsewhere.test:{port}", 403, "not on this sandbox's allow list"),
            ("CONNECT allowed.test:22", 403, "port 22 is not allowed"),
            ("CONNECT allowed.test:nope", 400, "bad port"),
            ("GET http://elsewhere.test:{port}/", 403, "not on this sandbox's allow list"),
            ("GET https://allowed.test:{port}/", 400, "only http:// URLs and CONNECT"),
            ("GET http://allowed.test:99999/", 400, "bad port"),
            ("GET /relative", 400, "only http:// URLs and CONNECT"),
        ],
    )
    async def test_refusals(
        self, upstream: Upstream, request_line: str, status: int, reason: str
    ) -> None:
        policy = local_policy(upstream.port)
        allow = ("allowed.test", "elsewhere.test" if "22" in request_line else "x.test")
        proxy = await proxy_for(policy, allow)
        line = request_line.format(port=upstream.port)
        answer = await exchange(proxy, f"{line} HTTP/1.1\r\n\r\n".encode())
        proxy.close()
        assert answer.startswith(f"HTTP/1.1 {status} ".encode()), answer
        assert reason.encode() in answer
        assert upstream.received == []

    async def test_a_name_that_resolves_to_the_inside_is_refused(self, upstream: Upstream) -> None:
        policy = local_policy(upstream.port, address_ok=public_address)
        proxy = await proxy_for(policy, ("inside.test",))
        request = f"CONNECT inside.test:{upstream.port} HTTP/1.1\r\n\r\n"
        answer = await exchange(proxy, request.encode())
        proxy.close()
        assert answer.startswith(b"HTTP/1.1 403 ")
        assert b"not public" in answer
        assert upstream.received == []
        assert policy.refused == ["inside.test resolves to an address that is not public"]

    async def test_one_private_answer_among_public_ones_is_enough_to_refuse(self) -> None:
        policy = EgressPolicy(resolve=names({"mixed.test": ["8.8.8.8", "10.1.2.3"]}))
        with pytest.raises(EgressRefusedError, match="not public"):
            await policy.open("mixed.test", 443, ["mixed.test"])

    async def test_names_that_do_not_resolve_or_answer(self, upstream: Upstream) -> None:
        policy = local_policy(
            upstream.port, resolve=names({"empty.test": [], "allowed.test": ["127.0.0.1"]})
        )
        with pytest.raises(EgressRefusedError, match="cannot resolve") as missing:
            await policy.open("unknown.test", upstream.port, ["unknown.test"])
        assert missing.value.status == HTTPStatus.BAD_GATEWAY
        with pytest.raises(EgressRefusedError, match="cannot resolve"):
            await policy.open("empty.test", upstream.port, ["empty.test"])
        assert upstream.server is not None
        port = upstream.port
        upstream.server.close()
        await upstream.server.wait_closed()
        with pytest.raises(EgressRefusedError, match="cannot reach") as unreachable:
            await policy.open("allowed.test", port, ["allowed.test"])
        assert unreachable.value.status == HTTPStatus.BAD_GATEWAY

    async def test_garbage_and_oversized_heads(self, upstream: Upstream) -> None:
        proxy = await proxy_for(local_policy(upstream.port), ("allowed.test",))
        assert (await exchange(proxy, b"hello\r\n\r\n")).startswith(b"HTTP/1.1 400 ")
        big = b"GET http://allowed.test/ HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n"
        assert (await exchange(proxy, big)).startswith(b"HTTP/1.1 431 ")
        # A client that goes before finishing its head gets nothing.
        assert await exchange(proxy, b"CONNECT allowed.test") == b""
        proxy.close()

    async def test_the_real_resolver(self) -> None:
        policy = EgressPolicy()
        assert await policy.resolve("localhost", 80)


# -- the namespace -------------------------------------------------------------


def in_namespace(path: Path, port: int) -> subprocess.CompletedProcess[str]:
    script = (
        "import socket, sys\n"
        f"s = socket.create_connection(('127.0.0.1', {port}), timeout=5)\n"
        "s.sendall(b'hi')\n"
        "print(s.recv(10).decode())\n"
        "print(len(socket.if_nameindex()))\n"
    )
    return subprocess.run(  # noqa: S603 - a fixed command
        ["nsenter", f"--net={path}", "--", "python3", "-I", "-c", script],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def answer_once(listener: socket.socket) -> None:
    listener.setblocking(True)  # noqa: FBT003 - socket API
    connection, _ = listener.accept()
    with connection:
        connection.sendall(connection.recv(10).upper())


class TestNamespace:
    @needs_root
    async def test_made_kept_entered_again_and_removed(self, tmp_path: Path) -> None:
        networks = NamespaceNetworks()
        path = tmp_path / "netns"
        listener = networks.listen(path, 3128)
        try:
            assert os.path.ismount(path)
            accepting = asyncio.create_task(asyncio.to_thread(answer_once, listener))
            result = await asyncio.to_thread(in_namespace, path, 3128)
            await accepting
            # Loopback and nothing else.
            assert result.stdout.split() == ["HI", "1"], result.stderr
        finally:
            listener.close()
        # As after a restart: the kept namespace is entered, not made again.
        listener = networks.listen(path, 3128)
        try:
            accepting = asyncio.create_task(asyncio.to_thread(answer_once, listener))
            result = await asyncio.to_thread(in_namespace, path, 3128)
            await accepting
            assert result.stdout.split() == ["HI", "1"], result.stderr
        finally:
            listener.close()
        # The host's own loopback is another one: nothing listens there.
        with pytest.raises(OSError, match="refused"):
            socket.create_connection(("127.0.0.1", 3128), timeout=2).close()
        networks.remove(path)
        assert not path.exists()

    @needs_root
    def test_a_namespace_that_cannot_be_kept_is_an_error(self, tmp_path: Path) -> None:
        def refuse(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(argv, 32, b"", b"mount: permission denied")

        networks = NamespaceNetworks(run=refuse)
        with pytest.raises(NetnsError, match="permission denied"):
            networks.listen(tmp_path / "netns", 3128)

    @needs_root
    def test_a_namespace_that_will_not_go_is_an_error(self, tmp_path: Path) -> None:
        path = tmp_path / "netns"
        NamespaceNetworks().listen(path, 3128).close()

        def refuse(argv: list[str]) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(argv, 32, b"", b"")

        try:
            with pytest.raises(NetnsError, match="exit code 32"):
                NamespaceNetworks(run=refuse).remove(path)
        finally:
            NamespaceNetworks().remove(path)

    def test_removing_one_that_was_never_kept(self, tmp_path: Path) -> None:
        path = tmp_path / "netns"
        path.touch()
        NamespaceNetworks().remove(path)
        assert not path.exists()
        NamespaceNetworks().remove(path)
