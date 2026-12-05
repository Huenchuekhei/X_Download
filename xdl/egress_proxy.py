"""Dual-protocol (HTTP CONNECT + SOCKS5) allowlist egress proxy for HK Flexus.

Pure Python 3.12 standard library asyncio server listening on a single port:
- Peeks the first byte of each incoming connection:
  - ``0x05`` -> SOCKS5 (RFC 1928) with mandatory Username/Password auth (RFC 1929).
  - Anything else -> HTTP CONNECT with mandatory Basic Proxy-Authorization.
- Enforces mandatory credentials (``HK_PROXY_USER`` / ``HK_PROXY_PASS``).
- Enforces optional source IP/CIDR allowlist (``HK_PROXY_ALLOWED_SOURCE_IPS``).
- Enforces mandatory domain allowlist (defaults to X/Twitter domains, ignoring
  wildcards such as ``*`` and rejecting all raw IP literal targets).
- Never logs passwords, auth headers, or proxy credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import ipaddress
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import struct
import sys
from typing import Callable, Iterable, Mapping

DEFAULT_ALLOWED_DOMAINS: tuple[str, ...] = (
    "x.com",
    "twitter.com",
    "twimg.com",
    "t.co",
)

_SOCKS5_VERSION = 0x05
_SOCKS5_METHOD_USERPASS = 0x02
_SOCKS5_METHOD_NO_ACCEPTABLE = 0xFF
_SOCKS5_AUTH_VERSION = 0x01
_SOCKS5_CMD_CONNECT = 0x01
_SOCKS5_ATYP_IPV4 = 0x01
_SOCKS5_ATYP_DOMAIN = 0x03
_SOCKS5_ATYP_IPV6 = 0x04

_SOCKS5_REP_SUCCEEDED = 0x00
_SOCKS5_REP_GENERAL_FAILURE = 0x01
_SOCKS5_REP_NOT_ALLOWED = 0x02
_SOCKS5_REP_HOST_UNREACHABLE = 0x04
_SOCKS5_REP_CONNECTION_REFUSED = 0x05
_SOCKS5_REP_CMD_NOT_SUPPORTED = 0x07
_SOCKS5_REP_ATYP_NOT_SUPPORTED = 0x08

_MAX_HTTP_HEADER_BYTES = 65536
_RELAY_CHUNK_SIZE = 65536


def _load_dotenv_stdlib(env_path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Pure-stdlib .env loader used when xdl.config is unavailable."""
    candidates: list[Path] = []
    if env_path is not None:
        candidates.append(Path(env_path))
    else:
        env_override = os.environ.get("XDL_ENV_FILE", "").strip()
        if env_override:
            candidates.append(Path(env_override))
        candidates.append(Path.cwd() / ".env")
        candidates.append(Path(__file__).resolve().parent.parent / ".env")

    chosen: Path | None = None
    for candidate in candidates:
        if candidate.is_file():
            chosen = candidate
            break
    if chosen is None:
        return {}

    loaded: dict[str, str] = {}
    for raw_line in chosen.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        elif "#" in val:
            # Strip inline comments for unquoted values (preceded by whitespace)
            for idx, ch in enumerate(val):
                if ch == "#" and idx > 0 and val[idx - 1].isspace():
                    val = val[:idx].rstrip()
                    break
        loaded[key] = val
        if override or key not in os.environ:
            os.environ[key] = val
    return loaded


def _load_dotenv(env_path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Load .env lazily via xdl.config if present, otherwise pure stdlib."""
    try:
        from xdl.config import load_dotenv_file  # type: ignore[import-not-found]
    except ImportError:
        return _load_dotenv_stdlib(env_path, override=override)
    return load_dotenv_file(env_path, override=override)


def _split_csv_or_iterable(values: Iterable[str] | str | None) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        return [part.strip() for part in values.split(",") if part.strip()]
    result: list[str] = []
    for item in values:
        for part in str(item).split(","):
            stripped = part.strip()
            if stripped:
                result.append(stripped)
    return result


def _is_raw_ip(host: str) -> bool:
    """Return True if host is an IP literal (IPv4, IPv6, bracketed, or numeric)."""
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return True
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        pass
    # Reject purely numeric / hex IPv4 shorthand forms (e.g. 2130706433, 0x7f000001)
    if cleaned.isdigit():
        return True
    if cleaned.lower().startswith("0x"):
        try:
            int(cleaned, 16)
            return True
        except ValueError:
            pass
    return False


def _normalize_domain_entry(entry: str) -> str | None:
    """Validate and normalize an allowlist domain; return None if invalid/wildcard."""
    domain = entry.strip().lower().rstrip(".")
    if not domain:
        return None
    if "*" in domain:
        return None
    if any(ch.isspace() or ch in "/\\:@[]?" for ch in domain):
        return None
    if domain.startswith(".") or ".." in domain:
        return None
    if _is_raw_ip(domain):
        return None
    return domain


def build_allowed_domains(extra: Iterable[str] | str | None = None) -> tuple[str, ...]:
    """Merge DEFAULT_ALLOWED_DOMAINS with extra entries, rejecting wildcards."""
    merged: list[str] = list(DEFAULT_ALLOWED_DOMAINS)
    seen = set(merged)
    for raw in _split_csv_or_iterable(extra):
        norm = _normalize_domain_entry(raw)
        if norm and norm not in seen:
            seen.add(norm)
            merged.append(norm)
    return tuple(merged)


def parse_allowed_source_ips(
    entries: Iterable[str] | str | None,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse comma-separated IP addresses or CIDRs into ip_network objects."""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in _split_csv_or_iterable(entries):
        networks.append(ipaddress.ip_network(raw, strict=False))
    return tuple(networks)


def _normalize_peer_ip(peer_ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not peer_ip or peer_ip == "unknown":
        return None
    cleaned = peer_ip.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_target_host_allowed(host: str, allowed_domains: Iterable[str]) -> bool:
    """Return True iff host is a valid domain matching or subdomain of allowed_domains."""
    if not host:
        return False
    raw = host.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False
    if "*" in raw or "/" in raw or "\\" in raw or "@" in raw or "?" in raw:
        return False
    if _is_raw_ip(raw):
        return False

    normalized = raw.lower().rstrip(".")
    if not normalized or normalized.startswith(".") or ".." in normalized:
        return False

    domains = [d for d in (_normalize_domain_entry(x) for x in allowed_domains) if d]
    if not domains:
        return False

    return any(normalized == d or normalized.endswith("." + d) for d in domains)


def _parse_host_port(authority: str) -> tuple[str, int]:
    """Parse HTTP CONNECT authority ``host:port`` or ``[ipv6]:port``."""
    text = authority.strip()
    if not text or any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ValueError("Invalid target authority")

    if text.startswith("["):
        end_bracket = text.find("]")
        if end_bracket == -1:
            raise ValueError("Malformed bracketed host")
        host = text[1:end_bracket]
        rest = text[end_bracket + 1:]
        if not rest:
            port = 443
        elif rest.startswith(":"):
            port_str = rest[1:]
            port = int(port_str)
        else:
            raise ValueError("Malformed bracketed authority")
    elif ":" in text:
        host, port_str = text.rsplit(":", 1)
        port = int(port_str)
    else:
        host = text
        port = 443

    if not host or not (1 <= port <= 65535):
        raise ValueError("Invalid host or port")
    return host, port


def _encode_socks5_reply(
    rep: int,
    sockname: tuple[str, ...] | None = None,
) -> bytes:
    """Build a RFC 1928 SOCKS5 reply packet."""
    if sockname and len(sockname) >= 2:
        ip_str = sockname[0]
        port = int(sockname[1])
        addr = _normalize_peer_ip(ip_str)
        if isinstance(addr, ipaddress.IPv4Address):
            return (
                bytes((_SOCKS5_VERSION, rep, 0x00, _SOCKS5_ATYP_IPV4))
                + addr.packed
                + struct.pack("!H", port)
            )
        if isinstance(addr, ipaddress.IPv6Address):
            return (
                bytes((_SOCKS5_VERSION, rep, 0x00, _SOCKS5_ATYP_IPV6))
                + addr.packed
                + struct.pack("!H", port)
            )
    return bytes((_SOCKS5_VERSION, rep, 0x00, _SOCKS5_ATYP_IPV4)) + b"\x00\x00\x00\x00" + b"\x00\x00"


class EgressProxyServer:
    """Asyncio dual-protocol (HTTP CONNECT + SOCKS5) allowlist egress proxy."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 10808,
        username: str = "",
        password: str = "",
        allowed_domains: Iterable[str] | str | None = None,
        allowed_source_ips: Iterable[str] | str | None = None,
        log_cb: Callable[[str], None] | None = None,
        *,
        connect_timeout: float = 20.0,
        io_timeout: float = 15.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.username = username or ""
        self.password = password or ""
        self._user_bytes = self.username.encode("utf-8")
        self._pass_bytes = self.password.encode("utf-8")
        self.allowed_domains: tuple[str, ...] = build_allowed_domains(allowed_domains)
        self.allowed_source_networks = parse_allowed_source_ips(allowed_source_ips)
        self.log_cb = log_cb
        self.connect_timeout = float(connect_timeout)
        self.io_timeout = float(io_timeout)
        self._logger = logger or logging.getLogger("xdl.egress_proxy")
        self._server: asyncio.Server | None = None
        self._active_tasks: set[asyncio.Task[None]] = set()

    @classmethod
    def from_env(
        cls,
        env_path: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
        log_cb: Callable[[str], None] | None = None,
        logger: logging.Logger | None = None,
    ) -> EgressProxyServer:
        """Construct an EgressProxyServer from environment variables and optional .env."""
        if environ is None:
            _load_dotenv(Path(env_path) if env_path else None, override=False)
            env: Mapping[str, str] = os.environ
        else:
            env = environ

        host = env.get("HK_PROXY_BIND_HOST", "").strip() or "0.0.0.0"
        port_raw = env.get("HK_PROXY_PORT", "").strip() or "10808"
        port = int(port_raw)
        username = env.get("HK_PROXY_USER", "")
        password = env.get("HK_PROXY_PASS", "")
        allowed_domains = env.get("HK_PROXY_ALLOWED_DOMAINS", "")
        allowed_source_ips = env.get("HK_PROXY_ALLOWED_SOURCE_IPS", "")

        return cls(
            host=host,
            port=port,
            username=username,
            password=password,
            allowed_domains=allowed_domains,
            allowed_source_ips=allowed_source_ips,
            log_cb=log_cb,
            logger=logger,
        )

    def _emit_log(self, message: str, level: int = logging.INFO) -> None:
        self._logger.log(level, "%s", message)
        if self.log_cb is not None:
            try:
                self.log_cb(message)
            except Exception:
                pass

    def _validate_credentials_configured(self) -> None:
        if not self.username.strip() or not self.password:
            raise ValueError(
                "HK_PROXY_USER and HK_PROXY_PASS are mandatory and must be non-empty"
            )

    def _verify_credentials(self, user_bytes: bytes, pass_bytes: bytes) -> bool:
        user_ok = hmac.compare_digest(user_bytes, self._user_bytes)
        pass_ok = hmac.compare_digest(pass_bytes, self._pass_bytes)
        return user_ok and pass_ok

    def _is_source_ip_allowed(self, peer_ip: str) -> bool:
        if not self.allowed_source_networks:
            return True
        addr = _normalize_peer_ip(peer_ip)
        if addr is None:
            return False
        return any(addr in net for net in self.allowed_source_networks)

    async def start(self) -> int:
        """Validate config, bind socket, and begin accepting connections."""
        self._validate_credentials_configured()
        if self._server is not None:
            return self.port

        self._server = await asyncio.start_server(
            self._accept_client,
            host=self.host,
            port=self.port,
            reuse_address=True,
        )
        if self._server.sockets:
            sockname = self._server.sockets[0].getsockname()
            if sockname and len(sockname) >= 2:
                self.port = int(sockname[1])

        src_desc = (
            ",".join(str(n) for n in self.allowed_source_networks)
            if self.allowed_source_networks
            else "<all>"
        )
        self._emit_log(
            f"START host={self.host} port={self.port} "
            f"allowed_domains={','.join(self.allowed_domains)} "
            f"allowed_source_ips={src_desc}"
        )
        return self.port

    async def stop(self) -> None:
        """Stop accepting connections and close active handlers."""
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass
        if self._active_tasks:
            tasks = list(self._active_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def serve_forever(self) -> None:
        """Start if needed and run until cancelled."""
        await self.start()
        assert self._server is not None
        try:
            await self._server.serve_forever()
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()

    async def __aenter__(self) -> EgressProxyServer:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.stop()

    def _accept_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def _close_writer(self, writer: asyncio.StreamWriter | None) -> None:
        if writer is None:
            return
        try:
            if not writer.is_closing():
                writer.close()
            await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
        except Exception:
            pass

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer_info = writer.get_extra_info("peername")
        raw_peer_ip = str(peer_info[0]) if peer_info and len(peer_info) >= 1 else "unknown"
        norm_peer = _normalize_peer_ip(raw_peer_ip)
        peer_ip = str(norm_peer) if norm_peer is not None else raw_peer_ip

        if not self._is_source_ip_allowed(peer_ip):
            self._emit_log(f"REJECT_SOURCE_IP peer={peer_ip}", logging.WARNING)
            await self._close_writer(writer)
            return

        upstream_writer: asyncio.StreamWriter | None = None
        try:
            try:
                first = await asyncio.wait_for(reader.readexactly(1), timeout=self.io_timeout)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                return

            if first[0] == _SOCKS5_VERSION:
                upstream_writer = await self._handle_socks5(reader, writer, peer_ip)
            else:
                upstream_writer = await self._handle_http_connect(first, reader, writer, peer_ip)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._emit_log(f"CLIENT_ERROR peer={peer_ip} err={type(exc).__name__}", logging.DEBUG)
        finally:
            await self._close_writer(upstream_writer)
            await self._close_writer(writer)

    async def _handle_http_connect(
        self,
        first_byte: bytes,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer_ip: str,
    ) -> asyncio.StreamWriter | None:
        buf = bytearray(first_byte)
        while b"\r\n\r\n" not in buf:
            if len(buf) >= _MAX_HTTP_HEADER_BYTES:
                writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return None
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=self.io_timeout)
            except (asyncio.TimeoutError, ConnectionError):
                return None
            if not chunk:
                return None
            buf.extend(chunk)

        header_end = buf.index(b"\r\n\r\n")
        header_bytes = bytes(buf[:header_end])
        leftover = bytes(buf[header_end + 4:])

        lines = header_bytes.split(b"\r\n")
        if not lines:
            return None
        try:
            request_line = lines[0].decode("latin-1")
            method, target, _version = request_line.split(" ", 2)
        except ValueError:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return None

        proxy_auth_value: str | None = None
        for raw_hdr in lines[1:]:
            if b":" not in raw_hdr:
                continue
            name_b, val_b = raw_hdr.split(b":", 1)
            if name_b.strip().lower() == b"proxy-authorization":
                proxy_auth_value = val_b.decode("latin-1").strip()
                break

        if not self._check_http_basic_auth(proxy_auth_value):
            self._emit_log(f"REJECT_AUTH peer={peer_ip} proto=http", logging.WARNING)
            writer.write(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b'Proxy-Authenticate: Basic realm="XDL Egress Proxy"\r\n'
                b"Connection: close\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            return None

        if method.upper() != "CONNECT":
            writer.write(
                b"HTTP/1.1 405 Method Not Allowed\r\n"
                b"Allow: CONNECT\r\n"
                b"Connection: close\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            return None

        try:
            host, port = _parse_host_port(target)
        except ValueError:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return None

        if not is_target_host_allowed(host, self.allowed_domains):
            self._emit_log(f"REJECT_DOMAIN peer={peer_ip} host={host}", logging.WARNING)
            writer.write(
                b"HTTP/1.1 403 Forbidden\r\n"
                b"Connection: close\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            return None

        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=self.connect_timeout,
            )
        except asyncio.TimeoutError:
            self._emit_log(f"UPSTREAM_TIMEOUT peer={peer_ip} host={host} port={port}", logging.WARNING)
            writer.write(b"HTTP/1.1 504 Gateway Timeout\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return None
        except OSError as exc:
            self._emit_log(
                f"UPSTREAM_ERROR peer={peer_ip} host={host} port={port} err={type(exc).__name__}",
                logging.WARNING,
            )
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return None

        self._emit_log(f"ALLOW peer={peer_ip} proto=http target={host}:{port}")
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()

        if leftover:
            upstream_writer.write(leftover)
            await upstream_writer.drain()

        await self._relay(reader, writer, upstream_reader, upstream_writer)
        return upstream_writer

    def _check_http_basic_auth(self, header_value: str | None) -> bool:
        if not header_value:
            return False
        parts = header_value.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "basic":
            return False
        try:
            decoded = base64.b64decode(parts[1].strip(), validate=True)
        except Exception:
            return False
        if b":" not in decoded:
            return False
        user_bytes, pass_bytes = decoded.split(b":", 1)
        return self._verify_credentials(user_bytes, pass_bytes)

    async def _handle_socks5(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer_ip: str,
    ) -> asyncio.StreamWriter | None:
        # 1. Method negotiation (VER=0x05 already read)
        try:
            nmethods_b = await asyncio.wait_for(reader.readexactly(1), timeout=self.io_timeout)
            nmethods = nmethods_b[0]
            methods = await asyncio.wait_for(reader.readexactly(nmethods), timeout=self.io_timeout)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            return None

        if _SOCKS5_METHOD_USERPASS not in methods:
            self._emit_log(f"REJECT_AUTH peer={peer_ip} proto=socks5", logging.WARNING)
            writer.write(bytes((_SOCKS5_VERSION, _SOCKS5_METHOD_NO_ACCEPTABLE)))
            await writer.drain()
            return None

        writer.write(bytes((_SOCKS5_VERSION, _SOCKS5_METHOD_USERPASS)))
        await writer.drain()

        # 2. RFC 1929 Username/Password authentication
        try:
            auth_hdr = await asyncio.wait_for(reader.readexactly(2), timeout=self.io_timeout)
            auth_ver, ulen = auth_hdr[0], auth_hdr[1]
            uname = await asyncio.wait_for(reader.readexactly(ulen), timeout=self.io_timeout)
            plen_b = await asyncio.wait_for(reader.readexactly(1), timeout=self.io_timeout)
            passwd = await asyncio.wait_for(reader.readexactly(plen_b[0]), timeout=self.io_timeout)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            return None

        if auth_ver != _SOCKS5_AUTH_VERSION or not self._verify_credentials(uname, passwd):
            self._emit_log(f"REJECT_AUTH peer={peer_ip} proto=socks5", logging.WARNING)
            writer.write(bytes((_SOCKS5_AUTH_VERSION, 0x01)))
            await writer.drain()
            return None

        writer.write(bytes((_SOCKS5_AUTH_VERSION, 0x00)))
        await writer.drain()

        # 3. SOCKS5 Request
        try:
            req_hdr = await asyncio.wait_for(reader.readexactly(4), timeout=self.io_timeout)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            return None

        ver, cmd, _rsv, atyp = req_hdr
        if ver != _SOCKS5_VERSION:
            return None

        try:
            if atyp == _SOCKS5_ATYP_IPV4:
                addr_bytes = await asyncio.wait_for(reader.readexactly(4), timeout=self.io_timeout)
                host = str(ipaddress.IPv4Address(addr_bytes))
            elif atyp == _SOCKS5_ATYP_IPV6:
                addr_bytes = await asyncio.wait_for(reader.readexactly(16), timeout=self.io_timeout)
                host = str(ipaddress.IPv6Address(addr_bytes))
            elif atyp == _SOCKS5_ATYP_DOMAIN:
                dlen_b = await asyncio.wait_for(reader.readexactly(1), timeout=self.io_timeout)
                domain_bytes = await asyncio.wait_for(
                    reader.readexactly(dlen_b[0]),
                    timeout=self.io_timeout,
                )
                host = domain_bytes.decode("utf-8", errors="replace")
            else:
                writer.write(_encode_socks5_reply(_SOCKS5_REP_ATYP_NOT_SUPPORTED))
                await writer.drain()
                return None

            port_bytes = await asyncio.wait_for(reader.readexactly(2), timeout=self.io_timeout)
            (port,) = struct.unpack("!H", port_bytes)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            return None

        if cmd != _SOCKS5_CMD_CONNECT:
            writer.write(_encode_socks5_reply(_SOCKS5_REP_CMD_NOT_SUPPORTED))
            await writer.drain()
            return None

        if port <= 0 or not is_target_host_allowed(host, self.allowed_domains):
            self._emit_log(f"REJECT_DOMAIN peer={peer_ip} host={host}", logging.WARNING)
            writer.write(_encode_socks5_reply(_SOCKS5_REP_NOT_ALLOWED))
            await writer.drain()
            return None

        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=self.connect_timeout,
            )
        except asyncio.TimeoutError:
            self._emit_log(f"UPSTREAM_TIMEOUT peer={peer_ip} host={host} port={port}", logging.WARNING)
            writer.write(_encode_socks5_reply(_SOCKS5_REP_HOST_UNREACHABLE))
            await writer.drain()
            return None
        except ConnectionRefusedError:
            self._emit_log(f"UPSTREAM_REFUSED peer={peer_ip} host={host} port={port}", logging.WARNING)
            writer.write(_encode_socks5_reply(_SOCKS5_REP_CONNECTION_REFUSED))
            await writer.drain()
            return None
        except OSError as exc:
            self._emit_log(
                f"UPSTREAM_ERROR peer={peer_ip} host={host} port={port} err={type(exc).__name__}",
                logging.WARNING,
            )
            writer.write(_encode_socks5_reply(_SOCKS5_REP_GENERAL_FAILURE))
            await writer.drain()
            return None

        self._emit_log(f"ALLOW peer={peer_ip} proto=socks5 target={host}:{port}")
        sockname = upstream_writer.get_extra_info("sockname")
        writer.write(_encode_socks5_reply(_SOCKS5_REP_SUCCEEDED, sockname))
        await writer.drain()

        await self._relay(reader, writer, upstream_reader, upstream_writer)
        return upstream_writer

    async def _relay(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    data = await src.read(_RELAY_CHUNK_SIZE)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, asyncio.CancelledError, OSError):
                pass
            finally:
                try:
                    if dst.can_write_eof() and not dst.is_closing():
                        dst.write_eof()
                except Exception:
                    pass

        t1 = asyncio.create_task(_pipe(client_reader, upstream_writer))
        t2 = asyncio.create_task(_pipe(upstream_reader, client_writer))
        try:
            await asyncio.gather(t1, t2)
        except asyncio.CancelledError:
            t1.cancel()
            t2.cancel()
            await asyncio.gather(t1, t2, return_exceptions=True)
            raise


def _configure_cli_logger(log_file: str | None = None, level_name: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("xdl.egress_proxy")
    logger.setLevel(getattr(logging, level_name.upper(), logging.INFO))
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


async def _run_server_until_stopped(server: EgressProxyServer) -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await server.start()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the HK Flexus dual-protocol egress proxy."""
    parser = argparse.ArgumentParser(
        description="X_Download HK Flexus dual-protocol (HTTP CONNECT + SOCKS5) egress proxy",
    )
    parser.add_argument("--env-file", default=None, help="Path to .env file")
    parser.add_argument("--host", default=None, help="Bind host (overrides HK_PROXY_BIND_HOST)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (overrides HK_PROXY_PORT)")
    parser.add_argument("--user", default=None, help="Proxy username (overrides HK_PROXY_USER)")
    parser.add_argument("--password", default=None, help="Proxy password (overrides HK_PROXY_PASS)")
    parser.add_argument(
        "--allowed-domains",
        default=None,
        help="Comma-separated extra allowed domains (merged with X defaults)",
    )
    parser.add_argument(
        "--allowed-source-ips",
        default=None,
        help="Comma-separated allowed source IP/CIDR entries",
    )
    parser.add_argument("--log-file", default=None, help="Optional rotating log file path")
    parser.add_argument("--log-level", default=None, help="Log level (default INFO)")
    args = parser.parse_args(argv)

    _load_dotenv(Path(args.env_file) if args.env_file else None, override=False)

    log_level = args.log_level or os.environ.get("XDL_LOG_LEVEL", "INFO")
    log_file = args.log_file
    if not log_file and os.environ.get("XDL_LOG_DIR", "").strip():
        log_file = str(Path(os.environ["XDL_LOG_DIR"].strip()) / "hk-egress-proxy.log")
    logger = _configure_cli_logger(log_file=log_file, level_name=log_level)

    host = args.host or os.environ.get("HK_PROXY_BIND_HOST", "").strip() or "0.0.0.0"
    port = args.port if args.port is not None else int(os.environ.get("HK_PROXY_PORT", "").strip() or "10808")
    username = args.user if args.user is not None else os.environ.get("HK_PROXY_USER", "")
    password = args.password if args.password is not None else os.environ.get("HK_PROXY_PASS", "")
    allowed_domains = (
        args.allowed_domains
        if args.allowed_domains is not None
        else os.environ.get("HK_PROXY_ALLOWED_DOMAINS", "")
    )
    allowed_source_ips = (
        args.allowed_source_ips
        if args.allowed_source_ips is not None
        else os.environ.get("HK_PROXY_ALLOWED_SOURCE_IPS", "")
    )

    try:
        server = EgressProxyServer(
            host=host,
            port=port,
            username=username,
            password=password,
            allowed_domains=allowed_domains,
            allowed_source_ips=allowed_source_ips,
            logger=logger,
        )
        server._validate_credentials_configured()
    except ValueError as exc:
        logger.error("Refusing to start egress proxy: %s", exc)
        return 2

    if not server.allowed_source_networks:
        logger.warning(
            "HK_PROXY_ALLOWED_SOURCE_IPS is empty; ensure cloud security group restricts port %d to sg-1 & Box IPs only!",
            server.port,
        )

    try:
        asyncio.run(_run_server_until_stopped(server))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
