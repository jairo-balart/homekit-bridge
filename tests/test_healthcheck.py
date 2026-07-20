import socket
import threading

import pytest
from hbridge import healthcheck


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("51826", 51826),
        ("1", 1),
        ("65535", 65535),
        ("0", healthcheck.DEFAULT_PORT),
        ("70000", healthcheck.DEFAULT_PORT),
        ("-5", healthcheck.DEFAULT_PORT),
        ("not-a-number", healthcheck.DEFAULT_PORT),
    ],
)
def test_port_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("HB_HEALTHCHECK_PORT", raw)
    assert healthcheck._port() == expected


def test_port_default_when_unset(monkeypatch):
    monkeypatch.delenv("HB_HEALTHCHECK_PORT", raising=False)
    assert healthcheck._port() == healthcheck.DEFAULT_PORT


def test_main_ok_when_port_open(monkeypatch):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]

    stop = threading.Event()

    def _accept():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
                conn.close()
            except OSError:
                continue

    thread = threading.Thread(target=_accept, daemon=True)
    thread.start()

    monkeypatch.setattr(healthcheck, "_local_address", lambda: "127.0.0.1")
    monkeypatch.setenv("HB_HEALTHCHECK_PORT", str(port))
    try:
        assert healthcheck.main() == 0
    finally:
        stop.set()
        thread.join(timeout=2)
        server.close()


def test_main_fails_when_port_closed(monkeypatch):
    # Hold a socket bound but not listening: connections are refused
    # deterministically, and keeping it open prevents another process from
    # racing in and accepting on the port (which made this test flaky).
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]

    monkeypatch.setattr(healthcheck, "_local_address", lambda: "127.0.0.1")
    monkeypatch.setenv("HB_HEALTHCHECK_PORT", str(port))
    try:
        assert healthcheck.main() == 1
    finally:
        probe.close()


def test_local_address_returns_string():
    assert isinstance(healthcheck._local_address(), str)


def test_local_address_uses_udp_fallback_when_helper_raises(monkeypatch):
    # If pyhap's get_local_address is unavailable/raises, _local_address must
    # fall back to the UDP source-address probe and still return a usable string.
    import pyhap.util as util

    def _boom():
        raise RuntimeError("helper unavailable")

    monkeypatch.setattr(util, "get_local_address", _boom)
    address = healthcheck._local_address()
    assert isinstance(address, str) and address


def test_local_address_falls_back_when_helper_returns_empty(monkeypatch):
    # A falsy helper result (no address) also drops through to the UDP probe.
    import pyhap.util as util

    monkeypatch.setattr(util, "get_local_address", lambda: "")
    address = healthcheck._local_address()
    assert isinstance(address, str) and address


def test_main_ok_over_ipv6(monkeypatch):
    # An IPv6-only bind must still be reachable: main() selects the socket
    # family from the resolved address rather than assuming AF_INET.
    if not socket.has_ipv6:
        pytest.skip("IPv6 not available")
    try:
        server = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("::1", 0))
    except OSError:
        pytest.skip("IPv6 loopback not available")
    server.listen()
    port = server.getsockname()[1]

    stop = threading.Event()

    def _accept():
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
                conn.close()
            except OSError:
                continue

    thread = threading.Thread(target=_accept, daemon=True)
    thread.start()

    monkeypatch.setattr(healthcheck, "_local_address", lambda: "::1")
    monkeypatch.setenv("HB_HEALTHCHECK_PORT", str(port))
    try:
        assert healthcheck.main() == 0
    finally:
        stop.set()
        thread.join(timeout=2)
        server.close()
