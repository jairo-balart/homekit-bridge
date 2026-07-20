"""Plugin system: registry and base class for platforms.

A *platform* is analogous to a Homebridge platform: it describes or discovers
one or more HomeKit accessories. Plugins register themselves with the
``@register_platform("name")`` decorator and are referenced by that name in the
configuration file.

Plugins may live either inside :mod:`hbridge.plugins` (built-in, auto-discovered)
or in a completely separate distribution that advertises an entry point in the
``hbridge.platforms`` group. In both cases importing the module triggers the
decorator and populates the registry.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, ClassVar

from pyhap.accessory import Accessory
from pyhap.accessory_driver import AccessoryDriver

log = logging.getLogger("hbridge.plugin")

_PLATFORMS: dict[str, type[Platform]] = {}

#: Entry-point group used to discover out-of-tree platform plugins.
ENTRY_POINT_GROUP = "hbridge.platforms"


def register_platform(name: str) -> Callable[[type[Platform]], type[Platform]]:
    """Class decorator registering a platform under ``name``."""

    def decorator(cls: type[Platform]) -> type[Platform]:
        existing = _PLATFORMS.get(name)
        if existing is not None and existing is not cls:
            raise ValueError(
                f"Platform '{name}' is already registered to "
                f"{existing.__module__}.{existing.__qualname__}"
            )
        cls.platform_name = name
        _PLATFORMS[name] = cls
        return cls

    return decorator


def get_platform(name: str) -> type[Platform]:
    """Return the registered platform class for ``name``."""
    if name not in _PLATFORMS:
        available = ", ".join(sorted(_PLATFORMS)) or "(none)"
        raise KeyError(f"Unknown platform: '{name}'. Registered platforms: {available}")
    return _PLATFORMS[name]


def registered_platforms() -> dict[str, type[Platform]]:
    """Return a copy of the current registry (useful for diagnostics/tests)."""
    return dict(_PLATFORMS)


def load_entry_point_platforms() -> None:
    """Import platform plugins advertised via the ``hbridge.platforms`` group."""
    from importlib import metadata

    # ``group=`` selection has been available since Python 3.10 (our floor).
    entry_points = metadata.entry_points(group=ENTRY_POINT_GROUP)

    for entry_point in entry_points:
        # Snapshot the registry so a plugin that registers a platform (via the
        # ``@register_platform`` import side effect) and *then* fails to import
        # cleanly does not leave a half-initialised platform class registered.
        snapshot = dict(_PLATFORMS)
        try:
            entry_point.load()
        except (Exception, SystemExit):
            # Don't let one broken external plugin prevent the rest of the
            # bridge from starting: log and continue with the others. A plugin
            # module that calls ``sys.exit()`` at import time raises SystemExit
            # (a BaseException, not an Exception), so catch that too -- while
            # still letting KeyboardInterrupt propagate.
            _PLATFORMS.clear()
            _PLATFORMS.update(snapshot)
            log.exception(
                "Failed to load external platform plugin '%s'", entry_point.name
            )


class Platform:
    """Base class for all platform plugins.

    Lifecycle
    ---------
    * :meth:`accessories` (required) returns the HomeKit accessories to publish.
    * :meth:`setup` is called once, before ``accessories()``, so a plugin can
      establish plugin-wide resources.
    * :meth:`teardown` is called once during shutdown to release them.
    """

    platform_name: ClassVar[str] = "base"

    def __init__(
        self,
        driver: AccessoryDriver,
        config: dict[str, Any],
        logger: logging.Logger,
    ) -> None:
        self.driver = driver
        self.config = config
        self.log = logger

    def setup(self) -> None:
        """Optional one-time initialisation hook. Default: no-op."""

    def accessories(self) -> list[Accessory]:
        """Return the list of HomeKit accessories provided by this platform."""
        raise NotImplementedError

    def teardown(self) -> None:
        """Optional cleanup hook invoked on shutdown. Default: no-op."""
