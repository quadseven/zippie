"""The home packet process for one colour (#805).

Two colours bind the same UDP port. This process does not open the tunnel,
read its key, or write address rules. Those stay on the pod that holds them.
"""

from __future__ import annotations

import os
import socket


def _ready_path() -> str:
    path = os.environ.get("ZIPPIE_PACKET_READY", "").strip()
    if not path:
        raise SystemExit("ZIPPIE_PACKET_READY is empty")
    return path


def listen(port: int) -> socket.socket:
    """Bind a UDP port that the other colour can bind at the same time."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if not hasattr(socket, "SO_REUSEPORT"):
            raise OSError("this host cannot share a UDP port")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        # Host network delivers the redirected packets on every address.
        sock.bind(("0.0.0.0", port))  # noqa: S104
    except Exception:
        sock.close()
        raise
    return sock


def main() -> None:
    raw = os.environ.get("ZIPPIE_TRANSPORT_PORT", "").strip()
    if not raw:
        raise SystemExit("ZIPPIE_TRANSPORT_PORT is empty")
    sock = listen(int(raw))
    with open(_ready_path(), "w", encoding="ascii") as ready:
        ready.write("ready\n")
    try:
        while True:
            sock.recvfrom(65535)
    finally:
        sock.close()


if __name__ == "__main__":
    main()
