"""Container health check: verify the HAP/HomeKit port accepts connections.

Used by the Docker ``HEALTHCHECK`` instruction. Exits ``0`` when the accessory
port is listening, ``1`` otherwise.

HAP-python binds the accessory to the host's primary LAN address (not loopback),
so the check must target that same address. It is discovered exactly the way
HAP-python does — via :func:`pyhap.util.get_local_address` — with a UDP-socket
fallback if that helper is unavailable. The port comes from
``HB_HEALTHCHECK_PORT`` (defaulting to the HomeKit accessory port 51826) so it
can track a non-default ``port`` set in ``config.yaml``.
"""

from __future__ import annotations

import os
import socket
import sys

DEFAULT_PORT = 51826


def _port() -> int:
    raw = os.environ.get("HB_HEALTHCHECK_PORT", str(DEFAULT_PORT))
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_PORT
    if not 1 <= port <= 65535:
        return DEFAULT_PORT
    return port


def _local_address() -> str:
    """Return the address HAP-python binds to (its primary LAN address)."""
    try:
        from pyhap.util import get_local_address

        address = get_local_address()
        if address:
            return str(address)
    except Exception:
        pass

    # Fallback: ask the OS which source address reaches an external host. No
    # packets are actually sent for a connected UDP socket. Try IPv4 first, then
    # IPv6, so a single-stack host still resolves a usable loopback family.
    for family, target in (
        (socket.AF_INET, "192.0.2.1"),  # TEST-NET-1, guaranteed unrouted
        (socket.AF_INET6, "2001:db8::1"),  # documentation prefix, unrouted
    ):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                probe.connect((target, 9))
                return str(probe.getsockname()[0])
        except OSError:
            continue
    return "::1" if socket.has_ipv6 else "127.0.0.1"


def main() -> int:
    port = _port()
    address = _local_address()
    # Pick the socket family from the resolved address so an IPv6-only host is
    # handled too. ``get_local_address`` is IPv4-only, but the fallback above can
    # return an IPv6 literal (or ``::1``), so the address is not guaranteed IPv4.
    try:
        family = socket.getaddrinfo(address, port, proto=socket.IPPROTO_TCP)[0][0]
    except (socket.gaierror, IndexError):
        family = socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.settimeout(3.0)
        return 0 if sock.connect_ex((address, port)) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
