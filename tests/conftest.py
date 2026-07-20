"""Shared test fixtures and lightweight fakes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from hbridge import _compat

_compat.apply()


@pytest.fixture(autouse=True, scope="session")
def _network_free_local_address():
    """Keep the whole suite network-free.

    HAP-python's ``AccessoryDriver`` (via ``pyhap.state.State.__init__``) discovers
    the host's outbound address by opening a UDP socket to ``8.8.8.8`` when no
    explicit ``address`` is given. That made the real-``AccessoryDriver`` fixtures
    and every ``build_driver`` test implicitly depend on a default route being
    present, contradicting the "network-free" test-suite guarantee. Pin the helper
    to loopback for the session so no fixture reaches for the network; tests that
    specifically exercise the address-probe fallback re-patch it themselves.
    """
    import pyhap.util as _util

    original = _util.get_local_address
    _util.get_local_address = lambda: "127.0.0.1"
    try:
        yield
    finally:
        _util.get_local_address = original


class FakeChar:
    """Minimal stand-in for a HAP characteristic."""

    def __init__(self, value=0):
        self.value = value
        self.history = []

    def set_value(self, value, should_notify=True):
        self.value = value
        self.history.append(value)


class FakeLoop:
    """Executes scheduled callbacks synchronously for deterministic tests."""

    def call_soon_threadsafe(self, func, *args):
        func(*args)

    def is_closed(self):
        return False


def make_fake_driver():
    return SimpleNamespace(loop=FakeLoop())


class FakePartition:
    def __init__(self, id=1, state="DISARM", status="", ready=True, options=None):
        self.id = id
        self.state = state
        self.status = status
        self.ready = ready
        self.options = options or []


class FakeStatus:
    def __init__(self, connected=True, partitions=None):
        self.connected = connected
        self.partitions = partitions if partitions is not None else [FakePartition()]


class FakeProcess:
    def __init__(self, status="succeeded", message="", error="", token="tok"):
        self.status = status
        self.message = message
        self.error = error
        self.token = token


@pytest.fixture
def temp_persist(tmp_path):
    return str(tmp_path / "accessory.state")
