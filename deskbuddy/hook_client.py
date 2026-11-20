"""Forward a Claude Code hook's stdin to the bridge: `python -m deskbuddy.hook_client <url>`.

Runs once per hook event, so it starts fast: it imports only `os`, `sys`, `socket` and `time`,
and writes the HTTP request by hand. It never fails Claude Code: whatever goes wrong (bridge down,
bad URL, empty or unreadable stdin) it prints nothing and exits 0.
"""
from __future__ import annotations

import os
import socket
import sys
import time

__all__ = ["TIMEOUT_SECONDS", "LOOPBACK_CONNECT_SECONDS", "read_stdin", "post", "main"]

TIMEOUT_SECONDS = 1.0          # whole request, connect included
# Connecting to a closed port on Windows is refused only after SYN retries (about 2 s), so a
# loopback connect gets a shorter limit: a listening bridge accepts in well under 1 ms.
LOOPBACK_CONNECT_SECONDS = 0.25
_LOOPBACK_HOSTS = ("localhost", "::1")
_CHUNK = 65536


def read_stdin() -> bytes:
    """All of stdin as bytes; empty when there is no usable stdin (pythonw without a pipe)."""
    chunks: list[bytes] = []
    try:
        while True:
            chunk = os.read(0, _CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        pass
    return b"".join(chunks)


def _split_url(url: str) -> tuple[str, int, str]:
    """(host, port, path) of a plain http URL. Raises ValueError for anything else."""
    scheme = "http://"
    if not url.startswith(scheme):
        raise ValueError(url)
    authority, slash, rest = url[len(scheme):].partition("/")
    path = slash + rest if slash else "/"
    if authority.startswith("["):                      # [::1]:47823
        host, _, after = authority[1:].partition("]")
        port_text = after[1:] if after.startswith(":") else ""
    else:
        host, colon, port_text = authority.rpartition(":")
        if not colon:
            host, port_text = authority, ""
    port = int(port_text) if port_text else 80
    if not host or not 0 < port < 65536:
        raise ValueError(url)
    return host, port, path


def post(url: str, body: bytes, timeout: float = TIMEOUT_SECONDS) -> bool:
    """POST `body` as application/json to `url`. True when the bridge answered 2xx.

    Never raises for network or URL problems; gives up after `timeout` seconds in total.
    """
    try:
        host, port, path = _split_url(url)
    except ValueError:
        return False
    deadline = time.monotonic() + timeout
    request = (
        f"POST {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii", "replace") + body
    try:
        loopback = host.startswith("127.") or host in _LOOPBACK_HOSTS
        connect_timeout = min(timeout, LOOPBACK_CONNECT_SECONDS) if loopback else timeout
        with socket.create_connection((host, port), timeout=connect_timeout) as conn:
            conn.settimeout(max(deadline - time.monotonic(), 0.01))
            conn.sendall(request)
            reply = conn.recv(64)
            # Read to the end before closing. Closing with reply bytes still unread makes
            # Windows reset the connection; the bridge answers before it processes the
            # hook, so a reset arriving mid-reply made it drop the event (33 of 200 lost).
            while reply:
                conn.settimeout(max(deadline - time.monotonic(), 0.01))
                if not conn.recv(1024):          # not-display: socket read size
                    break
    except (OSError, ValueError, UnicodeError):
        return False
    parts = reply.split(b" ", 2)
    return len(parts) >= 2 and parts[1].startswith(b"2")


def main(argv: list[str]) -> int:
    """Entry point. Always returns 0."""
    if len(argv) < 2:
        return 0
    body = read_stdin()
    if body.strip():
        post(argv[1], body)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
