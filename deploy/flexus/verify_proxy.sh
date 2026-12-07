#!/usr/bin/env bash
# Verify HK Flexus egress proxy enforces:
#   1. 407 Proxy Authentication Required when unauthenticated
#   2. 403 Forbidden for non-X domain (example.com)
#   3. Successful tunnel connectivity to X domain (x.com)
# Also prints Box-side egress IP discovery and remote proxy check commands.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../common.sh
source "${SCRIPT_DIR}/../common.sh"

xdl_load_env
xdl_detect_python

TARGET_HOST="${1:-}"
if [[ -z "$TARGET_HOST" ]]; then
  if [[ -n "${HK_PROXY_BIND_HOST:-}" && "${HK_PROXY_BIND_HOST}" != "0.0.0.0" && "${HK_PROXY_BIND_HOST}" != "::" ]]; then
    TARGET_HOST="${HK_PROXY_BIND_HOST}"
  else
    TARGET_HOST="127.0.0.1"
  fi
fi
TARGET_PORT="${HK_PROXY_PORT:-10808}"

if [[ -z "${HK_PROXY_USER:-}" || -z "${HK_PROXY_PASS:-}" ]]; then
  xdl_err "HK_PROXY_USER and HK_PROXY_PASS must be set to verify authenticated proxy requests."
  exit 2
fi

export TARGET_HOST TARGET_PORT

"$PYTHON_BIN" - <<'PY'
import base64
import os
import socket
import ssl
import sys

proxy_host = os.environ["TARGET_HOST"]
proxy_port = int(os.environ["TARGET_PORT"])
user = os.environ["HK_PROXY_USER"]
password = os.environ["HK_PROXY_PASS"]
auth_b64 = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")


def connect_and_send(req_bytes: bytes) -> tuple[str, socket.socket]:
    sock = socket.create_connection((proxy_host, proxy_port), timeout=15)
    sock.sendall(req_bytes)
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    head = bytes(buf).decode("latin-1", errors="replace")
    status_line = head.splitlines()[0] if head else ""
    return status_line, sock


# 1. Unauthenticated -> must return 407
status_407, s1 = connect_and_send(
    b"CONNECT api.x.com:443 HTTP/1.1\r\nHost: api.x.com:443\r\n\r\n"
)
s1.close()
print(f"[1/3] Unauthenticated CONNECT api.x.com:443 -> {status_407}")
if "407" not in status_407:
    print("FAIL: Expected HTTP 407 for unauthenticated request", file=sys.stderr)
    sys.exit(1)

# 2. Authenticated non-X domain -> must return 403
status_403, s2 = connect_and_send(
    f"CONNECT example.com:443 HTTP/1.1\r\n"
    f"Host: example.com:443\r\n"
    f"Proxy-Authorization: Basic {auth_b64}\r\n\r\n".encode("ascii")
)
s2.close()
print(f"[2/3] Authenticated CONNECT example.com:443 -> {status_403}")
if "403" not in status_403:
    print("FAIL: Expected HTTP 403 for non-X domain", file=sys.stderr)
    sys.exit(1)

# 3. Authenticated X domain -> must return 200 Connection Established and pass TLS/HTTPS
status_200, s3 = connect_and_send(
    f"CONNECT x.com:443 HTTP/1.1\r\n"
    f"Host: x.com:443\r\n"
    f"Proxy-Authorization: Basic {auth_b64}\r\n\r\n".encode("ascii")
)
print(f"[3/3] Authenticated CONNECT x.com:443 -> {status_200}")
if "200" not in status_200:
    s3.close()
    print("FAIL: Expected HTTP 200 for allowlisted x.com", file=sys.stderr)
    sys.exit(1)

ctx = ssl.create_default_context()
with ctx.wrap_socket(s3, server_hostname="x.com") as tls_sock:
    tls_sock.sendall(b"HEAD / HTTP/1.1\r\nHost: x.com\r\nConnection: close\r\n\r\n")
    first_chunk = tls_sock.recv(1024).decode("latin-1", errors="replace")
    first_line = first_chunk.splitlines()[0] if first_chunk else ""
    print(f"      TLS + HTTPS HEAD x.com -> {first_line}")
    if not first_line.startswith("HTTP/"):
        print("FAIL: Did not receive valid HTTPS response through tunnel", file=sys.stderr)
        sys.exit(1)

print("PASS: Local HK egress proxy verification succeeded (407 unauth, 403 non-X, 200 x.com).")
PY

cat <<EOF

Next step for Box-to-Flexus proxy connectivity:
1. Query Box egress IP (wake -> check IP -> sleep):
     simular-box wake main && simular-box exec -c "curl -s https://ifconfig.me" ; simular-box sleep main
2. Allow ONLY that Box IP on TCP ${TARGET_PORT} in:
   - Huawei Cloud Security Group
   - ufw (ufw allow from <BOX_IP> to any port ${TARGET_PORT} proto tcp)
   - ${REPO_DIR}/.env -> HK_PROXY_ALLOWED_SOURCE_IPS=<BOX_IP> (then restart xdl-proxy)
3. Verify Box can reach Flexus proxy before running heavy protected tasks:
   (wake Box -> curl -I --proxy http://<user>:<pass>@${HK_PROXY_HOST:-183.87.153.212}:${TARGET_PORT} https://x.com -> sleep Box)
EOF
