"""Asyncio localhost tests for xdl.egress_proxy."""

from __future__ import annotations

import asyncio
import base64
import os
import struct
import unittest
from unittest import mock

from xdl.egress_proxy import (
    DEFAULT_ALLOWED_DOMAINS,
    EgressProxyServer,
    build_allowed_domains,
    is_target_host_allowed,
    main as proxy_main,
)


def _basic_auth_header(user: str, password: str) -> str:
    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


async def _start_echo_server() -> tuple[asyncio.Server, int]:
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    return server, port


async def _read_http_head(reader: asyncio.StreamReader) -> bytes:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = await asyncio.wait_for(reader.read(4096), timeout=3.0)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


class TestEgressProxy(unittest.IsolatedAsyncioTestCase):
    async def test_refuses_startup_without_credentials(self) -> None:
        for user, password in (("", ""), ("u", ""), ("", "p"), ("   ", "p")):
            srv = EgressProxyServer("127.0.0.1", 0, user, password)
            with self.assertRaises(ValueError):
                await srv.start()

        with mock.patch.dict(
            os.environ,
            {"HK_PROXY_USER": "", "HK_PROXY_PASS": ""},
            clear=False,
        ):
            rc = proxy_main(["--host", "127.0.0.1", "--port", "0"])
            self.assertNotEqual(rc, 0)

    async def test_http_connect_rejects_missing_and_wrong_auth_with_407(self) -> None:
        logs: list[str] = []
        secret_pass = "s3cr3t-pass-never-log"
        async with EgressProxyServer(
            "127.0.0.1",
            0,
            "proxyuser",
            secret_pass,
            log_cb=logs.append,
        ) as srv:
            # Missing auth header
            r1, w1 = await asyncio.open_connection("127.0.0.1", srv.port)
            w1.write(b"CONNECT api.x.com:443 HTTP/1.1\r\nHost: api.x.com:443\r\n\r\n")
            await w1.drain()
            resp1 = await _read_http_head(r1)
            w1.close()
            await w1.wait_closed()
            self.assertIn(b"407 Proxy Authentication Required", resp1)

            # Wrong credentials
            r2, w2 = await asyncio.open_connection("127.0.0.1", srv.port)
            bad_hdr = _basic_auth_header("proxyuser", "wrong-pass")
            w2.write(
                f"CONNECT api.x.com:443 HTTP/1.1\r\n"
                f"Host: api.x.com:443\r\n"
                f"Proxy-Authorization: {bad_hdr}\r\n\r\n".encode("ascii")
            )
            await w2.drain()
            resp2 = await _read_http_head(r2)
            w2.close()
            await w2.wait_closed()
            self.assertIn(b"407 Proxy Authentication Required", resp2)

        joined_logs = "\n".join(logs)
        self.assertNotIn(secret_pass, joined_logs)
        self.assertNotIn("wrong-pass", joined_logs)
        self.assertNotIn("Basic ", joined_logs)

    async def test_socks5_rejects_missing_and_wrong_auth(self) -> None:
        logs: list[str] = []
        secret_pass = "socks-secret-never-log"
        async with EgressProxyServer(
            "127.0.0.1",
            0,
            "proxyuser",
            secret_pass,
            log_cb=logs.append,
        ) as srv:
            # Client offers only NO AUTH (0x00) -> server must respond 0x05 0xFF
            r1, w1 = await asyncio.open_connection("127.0.0.1", srv.port)
            w1.write(b"\x05\x01\x00")
            await w1.drain()
            method_reply = await asyncio.wait_for(r1.readexactly(2), timeout=3.0)
            w1.close()
            await w1.wait_closed()
            self.assertEqual(method_reply, b"\x05\xff")

            # Client offers USERPASS (0x02), sends wrong password -> 0x01 0x01
            r2, w2 = await asyncio.open_connection("127.0.0.1", srv.port)
            w2.write(b"\x05\x01\x02")
            await w2.drain()
            method_reply2 = await asyncio.wait_for(r2.readexactly(2), timeout=3.0)
            self.assertEqual(method_reply2, b"\x05\x02")

            u = b"proxyuser"
            p = b"badpass"
            w2.write(bytes((0x01, len(u))) + u + bytes((len(p),)) + p)
            await w2.drain()
            auth_reply = await asyncio.wait_for(r2.readexactly(2), timeout=3.0)
            w2.close()
            await w2.wait_closed()
            self.assertEqual(auth_reply, b"\x01\x01")

        joined_logs = "\n".join(logs)
        self.assertNotIn(secret_pass, joined_logs)
        self.assertNotIn("badpass", joined_logs)

    async def test_rejects_unlisted_source_ip_and_allows_listed_source_ip(self) -> None:
        logs: list[str] = []
        async with EgressProxyServer(
            "127.0.0.1",
            0,
            "u",
            "p",
            allowed_source_ips=["10.99.0.0/16"],
            log_cb=logs.append,
        ) as srv:
            r, w = await asyncio.open_connection("127.0.0.1", srv.port)
            try:
                w.write(b"CONNECT x.com:443 HTTP/1.1\r\nHost: x.com:443\r\n\r\n")
                await w.drain()
                data = await asyncio.wait_for(r.read(1024), timeout=3.0)
                self.assertEqual(data, b"")
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                # Windows ProactorEventLoop raises ConnectionResetError on immediate close
                pass
            finally:
                w.close()
                try:
                    await w.wait_closed()
                except Exception:
                    pass

        self.assertTrue(any("REJECT_SOURCE_IP" in line and "127.0.0.1" in line for line in logs))

        # Now allow 127.0.0.1/32 -> reaches auth step (returns 407 instead of closing)
        async with EgressProxyServer(
            "127.0.0.1",
            0,
            "u",
            "p",
            allowed_source_ips=["127.0.0.1/32"],
        ) as srv_allowed:
            r2, w2 = await asyncio.open_connection("127.0.0.1", srv_allowed.port)
            w2.write(b"CONNECT x.com:443 HTTP/1.1\r\nHost: x.com:443\r\n\r\n")
            await w2.drain()
            resp = await _read_http_head(r2)
            w2.close()
            await w2.wait_closed()
            self.assertIn(b"407 Proxy Authentication Required", resp)

    async def test_rejects_non_allowlisted_domain_with_403_and_socks5_0x02(self) -> None:
        logs: list[str] = []
        async with EgressProxyServer(
            "127.0.0.1",
            0,
            "u",
            "p",
            log_cb=logs.append,
        ) as srv:
            auth_hdr = _basic_auth_header("u", "p")
            for bad_host in ("example.com", "notx.com", "x.com.evil.com"):
                r, w = await asyncio.open_connection("127.0.0.1", srv.port)
                w.write(
                    f"CONNECT {bad_host}:443 HTTP/1.1\r\n"
                    f"Host: {bad_host}:443\r\n"
                    f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("ascii")
                )
                await w.drain()
                resp = await _read_http_head(r)
                w.close()
                await w.wait_closed()
                self.assertIn(b"403 Forbidden", resp)
                self.assertIn(f"REJECT_DOMAIN peer=127.0.0.1 host={bad_host}", logs)

            # SOCKS5 non-allowlisted domain -> reply REP=0x02
            r_s, w_s = await asyncio.open_connection("127.0.0.1", srv.port)
            w_s.write(b"\x05\x01\x02")
            await w_s.drain()
            self.assertEqual(await asyncio.wait_for(r_s.readexactly(2), timeout=3.0), b"\x05\x02")
            w_s.write(b"\x01\x01u\x01p")
            await w_s.drain()
            self.assertEqual(await asyncio.wait_for(r_s.readexactly(2), timeout=3.0), b"\x01\x00")
            domain = b"example.com"
            w_s.write(b"\x05\x01\x00\x03" + bytes((len(domain),)) + domain + struct.pack("!H", 443))
            await w_s.drain()
            socks_resp = await asyncio.wait_for(r_s.readexactly(10), timeout=3.0)
            w_s.close()
            await w_s.wait_closed()
            self.assertEqual(socks_resp[0], 0x05)
            self.assertEqual(socks_resp[1], 0x02)

    async def test_rejects_wildcard_bypass_and_raw_ip_targets(self) -> None:
        # Wildcards ignored in allowlist config; empty list never bypasses
        self.assertEqual(build_allowed_domains(["*", "*.example.com"]), DEFAULT_ALLOWED_DOMAINS)
        self.assertFalse(is_target_host_allowed("example.com", ["*"]))
        self.assertFalse(is_target_host_allowed("*", ["*"]))
        self.assertFalse(is_target_host_allowed("1.1.1.1", DEFAULT_ALLOWED_DOMAINS))
        self.assertFalse(is_target_host_allowed("[::1]", DEFAULT_ALLOWED_DOMAINS))

        logs: list[str] = []
        async with EgressProxyServer(
            "127.0.0.1",
            0,
            "u",
            "p",
            allowed_domains=["*", "*.evil.com"],
            log_cb=logs.append,
        ) as srv:
            auth_hdr = _basic_auth_header("u", "p")
            for target in ("1.1.1.1:443", "127.0.0.1:80", "[::1]:443", "*:443", "foo.evil.com:443"):
                r, w = await asyncio.open_connection("127.0.0.1", srv.port)
                w.write(
                    f"CONNECT {target} HTTP/1.1\r\n"
                    f"Host: {target}\r\n"
                    f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("ascii")
                )
                await w.drain()
                resp = await _read_http_head(r)
                w.close()
                await w.wait_closed()
                self.assertIn(b"403 Forbidden", resp, f"Expected 403 for {target}")

            # SOCKS5 raw IPv4 ATYP=0x01 (1.1.1.1) and DOMAIN ATYP=0x03 ("1.1.1.1") -> 0x02
            for req_pkt in (
                b"\x05\x01\x00\x01" + bytes((1, 1, 1, 1)) + struct.pack("!H", 443),
                b"\x05\x01\x00\x03\x071.1.1.1" + struct.pack("!H", 443),
            ):
                r_s, w_s = await asyncio.open_connection("127.0.0.1", srv.port)
                w_s.write(b"\x05\x01\x02")
                await w_s.drain()
                self.assertEqual(await asyncio.wait_for(r_s.readexactly(2), timeout=3.0), b"\x05\x02")
                w_s.write(b"\x01\x01u\x01p")
                await w_s.drain()
                self.assertEqual(await asyncio.wait_for(r_s.readexactly(2), timeout=3.0), b"\x01\x00")
                w_s.write(req_pkt)
                await w_s.drain()
                socks_resp = await asyncio.wait_for(r_s.readexactly(10), timeout=3.0)
                w_s.close()
                await w_s.wait_closed()
                self.assertEqual(socks_resp[1], 0x02)

    async def test_allows_allowlisted_domains_through_http_and_socks5_tunnel(self) -> None:
        echo_srv, echo_port = await _start_echo_server()
        orig_open_connection = asyncio.open_connection
        seen_targets: list[tuple[str, int]] = []

        async def _fake_open_connection(host: str, port: int, *args: object, **kwargs: object):
            if host in {"api.x.com", "x.com", "pbs.twimg.com", "t.co"}:
                seen_targets.append((host, port))
                return await orig_open_connection("127.0.0.1", echo_port)
            return await orig_open_connection(host, port, *args, **kwargs)

        try:
            async with EgressProxyServer("127.0.0.1", 0, "u", "p") as srv:
                with mock.patch("xdl.egress_proxy.asyncio.open_connection", side_effect=_fake_open_connection):
                    # 1. HTTP CONNECT tunnel to api.x.com
                    r_h, w_h = await orig_open_connection("127.0.0.1", srv.port)
                    auth_hdr = _basic_auth_header("u", "p")
                    w_h.write(
                        f"CONNECT api.x.com:443 HTTP/1.1\r\n"
                        f"Host: api.x.com:443\r\n"
                        f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("ascii")
                    )
                    await w_h.drain()
                    head = await _read_http_head(r_h)
                    self.assertIn(b"200 Connection Established", head)

                    payload = b"hello-http-tunnel-x"
                    w_h.write(payload)
                    await w_h.drain()
                    echoed = await asyncio.wait_for(r_h.readexactly(len(payload)), timeout=3.0)
                    self.assertEqual(echoed, payload)
                    w_h.close()
                    await w_h.wait_closed()

                    # 2. SOCKS5 tunnel to x.com
                    r_s, w_s = await orig_open_connection("127.0.0.1", srv.port)
                    w_s.write(b"\x05\x01\x02")
                    await w_s.drain()
                    self.assertEqual(await asyncio.wait_for(r_s.readexactly(2), timeout=3.0), b"\x05\x02")
                    w_s.write(b"\x01\x01u\x01p")
                    await w_s.drain()
                    self.assertEqual(await asyncio.wait_for(r_s.readexactly(2), timeout=3.0), b"\x01\x00")

                    domain = b"x.com"
                    w_s.write(b"\x05\x01\x00\x03" + bytes((len(domain),)) + domain + struct.pack("!H", 443))
                    await w_s.drain()
                    socks_hdr = await asyncio.wait_for(r_s.readexactly(4), timeout=3.0)
                    self.assertEqual(socks_hdr[:2], b"\x05\x00")
                    atyp = socks_hdr[3]
                    if atyp == 0x01:
                        await asyncio.wait_for(r_s.readexactly(6), timeout=3.0)
                    elif atyp == 0x04:
                        await asyncio.wait_for(r_s.readexactly(18), timeout=3.0)

                    socks_payload = b"hello-socks5-tunnel-x"
                    w_s.write(socks_payload)
                    await w_s.drain()
                    echoed_s = await asyncio.wait_for(r_s.readexactly(len(socks_payload)), timeout=3.0)
                    self.assertEqual(echoed_s, socks_payload)
                    w_s.close()
                    await w_s.wait_closed()

            self.assertEqual(seen_targets, [("api.x.com", 443), ("x.com", 443)])
        finally:
            echo_srv.close()
            await echo_srv.wait_closed()


if __name__ == "__main__":
    unittest.main()
