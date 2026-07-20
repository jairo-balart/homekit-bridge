from __future__ import annotations

import asyncio

from hbridge import _compat
from hbridge._compat import _NoopChildWatcher


def test_apply_installs_attributes():
    _compat.apply()
    # Whether or not the interpreter still ships the real classes, the names
    # HAP-python relies on must exist after apply().
    assert hasattr(asyncio, "SafeChildWatcher")
    assert hasattr(asyncio, "set_child_watcher")
    assert hasattr(asyncio, "AbstractChildWatcher")


def test_apply_is_idempotent():
    _compat.apply()
    _compat.apply()


def test_noop_watcher_full_interface():
    watcher = _NoopChildWatcher()
    watcher.attach_loop(None)
    assert watcher.add_child_handler(1, lambda *a: None) is None
    assert watcher.remove_child_handler(1) is False
    assert watcher.is_active() is True
    with watcher as w:
        assert w is watcher
    watcher.close()
