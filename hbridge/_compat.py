"""Cross-version Python compatibility shims for HAP-python.

HAP-python (<= 5.x) calls ``asyncio.set_child_watcher()`` /
``asyncio.SafeChildWatcher`` from ``AccessoryDriver.start()`` when it configures
the event loop. ``SafeChildWatcher`` was deprecated in CPython 3.12 and
**removed** in 3.14 (see https://github.com/python/cpython/issues/94597 and
https://github.com/ikalchev/HAP-python/issues/446).

This bridge's own entry point (:mod:`hbridge.__main__`) drives the loop via
``AccessoryDriver.async_start()`` and never calls ``start()``, so it does not hit
that code path. These shims are kept purely as **defence in depth**: they install
a no-op watcher covering the ``AbstractChildWatcher`` interface so that
``AccessoryDriver.start()`` still works on interpreters that no longer ship the
deprecated API — for example if a future change here, a plugin, or third-party
code calls ``start()`` directly. The no-op ``set_child_watcher`` intentionally
does not retain the watcher and ``get_child_watcher`` returns a fresh instance
(they do not round-trip the same object), which is harmless here because this
bridge never spawns child processes, so a real child watcher is unnecessary.

The shim is intentionally conservative: it implements the complete
``asyncio.AbstractChildWatcher`` surface (including the context-manager
protocol) so it keeps working even if a future HAP-python release exercises more
of the interface. Remove this module once the minimum supported HAP-python
version no longer references child watchers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import TracebackType
from typing import Any


class _NoopChildWatcher:
    """A no-op stand-in implementing the ``AbstractChildWatcher`` interface."""

    def add_child_handler(
        self, pid: int, callback: Callable[..., Any], *args: Any
    ) -> None:
        # No children are ever spawned; nothing to track.
        return None

    def remove_child_handler(self, pid: int) -> bool:
        return False

    def attach_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        return None

    def close(self) -> None:
        return None

    def is_active(self) -> bool:
        return True

    def __enter__(self) -> _NoopChildWatcher:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


def apply() -> None:
    """Install the compatibility shims. Safe and idempotent to call repeatedly.

    ``setattr`` is used deliberately: these attributes may be *absent* on the
    running interpreter (that is the entire reason for the shim), so a plain
    attribute assignment would trip static analysis that assumes they exist.
    """
    if not hasattr(asyncio, "AbstractChildWatcher"):
        setattr(asyncio, "AbstractChildWatcher", _NoopChildWatcher)  # noqa: B010

    if not hasattr(asyncio, "SafeChildWatcher"):
        setattr(asyncio, "SafeChildWatcher", _NoopChildWatcher)  # noqa: B010

    if not hasattr(asyncio, "get_child_watcher"):
        setattr(asyncio, "get_child_watcher", lambda: _NoopChildWatcher())  # noqa: B010

    if not hasattr(asyncio, "set_child_watcher"):
        setattr(asyncio, "set_child_watcher", lambda watcher: None)  # noqa: B010
