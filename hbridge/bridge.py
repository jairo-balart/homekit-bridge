"""Build the HomeKit bridge (AccessoryDriver + Bridge) from the configuration."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from pyhap.accessory import Bridge
from pyhap.accessory_driver import (
    LEADING_TRAILING_SPACE_DASH,
    VALID_MDNS_REGEX,
    AccessoryDriver,
)

from . import plugins
from ._compat import apply as _compat_apply
from .config import ConfigError
from .plugin import Platform, get_platform

log = logging.getLogger("hbridge.core")

# HAP-python advertises the bridge over mDNS as a service *instance* label of the
# form ``f"{valid_name} {short_mac}"`` (accessory_driver.py), where ``short_mac``
# is the last 8 characters of the colon-formatted MAC with the colons removed --
# i.e. the final 3 octets, 6 hex characters -- and ``valid_name`` is the bridge
# name with every run of characters outside ``[A-Za-z0-9-]`` collapsed to a single
# space and leading or trailing spaces/dashes stripped. A DNS label may be at most
# 63 bytes, so the sanitized name is bounded by ``63 - len(short_mac) - len(" ")``
# = 56 bytes.
_MDNS_LABEL_MAX = 63
_MDNS_SHORT_MAC_LEN = 6
_BRIDGE_NAME_MAX = _MDNS_LABEL_MAX - _MDNS_SHORT_MAC_LEN - 1


def _mdns_sanitized_name(name: str) -> str:
    """Mirror HAP-python's mDNS instance-name sanitization for validation.

    Reuses HAP-python's own regexes (rather than reimplementing the rules) so
    this stays in lockstep with the exact ``valid_name`` the driver will publish.
    """
    return re.sub(LEADING_TRAILING_SPACE_DASH, "", re.sub(VALID_MDNS_REGEX, " ", name))


def _validate_bridge_name(name: str) -> None:
    """Reject bridge names HAP-python cannot advertise over mDNS.

    HAP-python only *sanitizes* the name (it never truncates it), so an
    over-long or punctuation-only ``bridge.name`` is not caught until the mDNS
    service is registered at runtime, where zeroconf raises
    ``BadTypeInNameException``. That surfaces as a restartable exit 1 (the systemd
    unit retries forever) for what is really a permanent misconfiguration. Fail
    fast here as a ``ConfigError`` (exit 2) instead, mirroring the rest of the
    up-front config validation.
    """
    sanitized = _mdns_sanitized_name(name)
    if not sanitized:
        raise ConfigError(
            "bridge.name must contain at least one letter or digit; "
            f"{name!r} reduces to an empty mDNS name and cannot be advertised"
        )
    # The sanitized name is ASCII (letters/digits/dashes/spaces), so its byte
    # length equals its character length.
    if len(sanitized) > _BRIDGE_NAME_MAX:
        raise ConfigError(
            f"bridge.name is too long: after mDNS sanitization it is "
            f"{len(sanitized)} characters but HomeKit allows at most "
            f"{_BRIDGE_NAME_MAX} (a per-bridge suffix is appended). Shorten "
            f"{name!r}"
        )


def _ensure_persist_dir(persist_file: str) -> None:
    # ``AccessoryDriver`` runs the persist path through ``os.path.expanduser``
    # (accessory_driver.py) before reading or writing it, so we must expand ``~``
    # the same way here or a tilde path would make us create the wrong directory
    # while HAP-python persists its state somewhere else entirely.
    directory = os.path.dirname(os.path.abspath(os.path.expanduser(persist_file)))
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise ConfigError(
            f"Cannot create the state directory {directory!r} for "
            f"'bridge.persist_file' ({exc.strerror or exc}); check the path and "
            "permissions"
        ) from exc


def build_driver(config: dict[str, Any]) -> AccessoryDriver:
    """Create the ``AccessoryDriver`` and ``Bridge`` and load all platforms.

    ``config`` must be a validated configuration (as returned by
    :func:`hbridge.config.load_config`): ``_validate_bridge`` has already coerced
    and defaulted ``bridge.port`` (int) and ``bridge.persist_file`` (str), so this
    function trusts those normalized values as the single source of truth rather
    than re-applying defaults that could drift from the validator's.

    Each platform is fully materialised (``setup()`` then ``accessories()``)
    before the next is loaded, and the bridge is attached to the driver only
    after every platform has succeeded. Any failure tears the already-loaded
    platforms down in reverse order and closes the driver's event loop, so a
    failed startup never leaks platform resources or file descriptors.
    """
    bridge_cfg = config["bridge"]

    # Install the HAP-python child-watcher compatibility shims before returning a
    # driver a caller might ``start()``. The CLI entry point applies them too, but
    # ``build_driver`` is the public build API, so applying them here guarantees
    # the documented defence-in-depth (see :mod:`hbridge._compat`) also covers
    # code that builds a driver directly on an interpreter without the deprecated
    # ``asyncio`` child-watcher API. Idempotent and safe to call repeatedly.
    _compat_apply()

    # Load external entry-point plugins now (deferred from import time so that
    # ``--version`` and other lightweight commands never execute third-party
    # code). Built-in plugins are already registered at import.
    plugins.load_entry_point_platforms()

    persist_file = bridge_cfg["persist_file"]
    _ensure_persist_dir(persist_file)

    driver = AccessoryDriver(
        port=bridge_cfg["port"],
        persist_file=persist_file,
        pincode=str(bridge_cfg["pin"]).encode("ascii"),
    )

    platforms: list[Platform] = []
    try:
        bridge_name = bridge_cfg.get("name", "PyBridge")
        _validate_bridge_name(bridge_name)
        bridge = Bridge(driver, bridge_name)

        for entry in config.get("platforms", []):
            name = entry["platform"]
            try:
                platform_cls = get_platform(name)
            except KeyError as exc:
                raise ConfigError(str(exc)) from exc

            platform = platform_cls(driver, entry, logging.getLogger(f"hbridge.{name}"))
            # Register the platform for teardown *before* running setup(), so a
            # failure inside its own setup() still gets a chance to release any
            # resources it partially acquired.
            platforms.append(platform)
            platform.setup()
            # Materialise the full accessory list *before* attaching anything so
            # a mid-list failure cannot leave the bridge partially populated.
            accessories = list(platform.accessories())
            for accessory in accessories:
                bridge.add_accessory(accessory)
            log.info(
                "Platform '%s' loaded (%d accessor%s)",
                name,
                len(accessories),
                "y" if len(accessories) == 1 else "ies",
            )

        if not bridge.accessories:
            log.warning("No accessories were loaded; check the 'platforms' section")

        try:
            driver.add_accessory(accessory=bridge)
        except OSError as exc:
            # ``add_accessory`` persists (or loads) the accessory state file, so
            # a bad path or permissions surface here as an OSError. Reclassify it
            # as a ConfigError -- like the persist-dir creation above -- so the
            # entry point reports a clean configuration message instead of a
            # traceback. The outer handler still runs the platform teardown.
            raise ConfigError(
                f"Cannot access the state file {persist_file!r} for "
                f"'bridge.persist_file' ({exc.strerror or exc}); check the path "
                "and permissions"
            ) from exc
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            # A corrupt or schema-invalid persisted state file makes HAP-python
            # raise while decoding it: a JSON list instead of the expected mapping
            # -> TypeError, truncated/invalid JSON -> ValueError, a missing key ->
            # KeyError, or a field of the wrong shape (e.g. ``paired_clients`` as a
            # list, whose ``.items()`` call fails) -> AttributeError. Report it as
            # a ConfigError advising a restore rather than letting an opaque
            # traceback escape.
            raise ConfigError(
                f"The state file {persist_file!r} for 'bridge.persist_file' is "
                f"corrupt or has an unexpected format ({type(exc).__name__}: "
                f"{exc}); restore a known-good copy or delete it to re-pair"
            ) from exc
    except BaseException:
        # Tear down in reverse registration order, then close the driver's event
        # loop so its file descriptors/executor do not leak on a failed startup.
        # Catch ``BaseException`` (not just ``Exception``) so a plugin setup that
        # raises ``SystemExit``/``KeyboardInterrupt`` still triggers cleanup before
        # the exception propagates.
        for platform in reversed(platforms):
            try:
                platform.teardown()
            except BaseException:
                # Best-effort cleanup: never let one platform's teardown failure
                # (including SystemExit) abort the remaining teardowns and leak
                # their resources.
                log.exception("Error tearing down platform during failed startup")
        _close_driver(driver)
        raise

    # Retain platforms so their teardown hooks can run on shutdown.
    driver.hbridge_platforms = platforms
    return driver


def _close_driver(driver: AccessoryDriver) -> None:
    """Best-effort release of a driver that was never started."""
    loop = getattr(driver, "loop", None)
    if loop is not None and not loop.is_closed():
        try:
            loop.close()
        except Exception:
            log.exception("Error closing driver event loop during failed startup")


def teardown_platforms(driver: AccessoryDriver) -> None:
    """Invoke ``teardown()`` on every platform attached to ``driver``."""
    for platform in reversed(getattr(driver, "hbridge_platforms", [])):
        try:
            platform.teardown()
        except BaseException:
            # Best-effort cleanup: one platform's teardown failure (including a
            # SystemExit) must not abort the remaining teardowns and leak their
            # resources during shutdown.
            log.exception("Error during platform teardown")
