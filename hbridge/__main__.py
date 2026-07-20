"""Command-line entry point: ``python -m hbridge [config]`` / ``hbridge``."""

from __future__ import annotations

import argparse
import errno
import logging
import signal
import sys
from typing import TYPE_CHECKING

from . import __version__, _compat

# Install interpreter-compatibility shims before anything touches the asyncio
# child-watcher machinery inside HAP-python.
_compat.apply()

from .bridge import build_driver, teardown_platforms  # noqa: E402
from .config import ConfigError, generate_pin, load_config  # noqa: E402

if TYPE_CHECKING:
    from pyhap.accessory_driver import AccessoryDriver

log = logging.getLogger("hbridge")


def _run_driver(driver: AccessoryDriver) -> BaseException | None:
    """Run the HAP event loop, failing fast on a fatal startup error.

    HAP-python's :meth:`AccessoryDriver.start` schedules ``async_start()`` as a
    fire-and-forget task whose exception is never retrieved. A fatal startup
    failure -- most commonly the HAP port already being in use -- would
    otherwise be logged once by asyncio and then leave ``run_forever`` spinning
    with no HAP server and no mDNS advertisement: a process that looks alive to
    systemd or Docker yet can never be paired. We supervise the startup
    coroutine so such a failure stops the loop and surfaces a non-zero exit
    status, while runtime errors keep flowing to asyncio's default handler
    (logged, loop keeps serving).

    A child watcher is intentionally not configured here: this bridge never
    spawns subprocesses (see :mod:`hbridge._compat`), so the deprecated watcher
    machinery that ``AccessoryDriver.start`` installs is unnecessary.
    """
    loop = driver.loop
    startup_error: dict[str, BaseException | None] = {"exc": None}

    async def _supervised_start() -> None:
        try:
            await driver.async_start()
        except BaseException as exc:  # surfaced, then the loop is stopped
            startup_error["exc"] = exc
            log.error("Failed to start the HAP server: %s", exc)
            loop.stop()

    try:
        loop.create_task(_supervised_start())
        loop.run_forever()
    except KeyboardInterrupt:
        # Only reached when a caller drives the loop without installing the
        # signal handlers below (e.g. a direct ``_run_driver`` call); the normal
        # entry point registers a SIGINT handler so this is a defensive fallback.
        log.debug("Received a keyboard interrupt; stopping the bridge.")
        loop.call_soon_threadsafe(loop.create_task, _supervised_stop(driver))
        loop.run_forever()
    return startup_error["exc"]


async def _supervised_stop(driver: AccessoryDriver) -> None:
    """Stop the driver, always halting the loop even if HAP cleanup raises.

    HAP-python's ``async_stop`` performs mDNS unregistration *before* it calls
    ``loop.stop()`` and has no ``finally`` guard, so an error during cleanup
    would otherwise leave ``run_forever`` spinning and block a SIGTERM shutdown
    indefinitely. Wrapping it guarantees the loop always stops.
    """
    try:
        await driver.async_stop()
    except BaseException as exc:  # cleanup is best-effort; the loop must stop
        log.error("Error while stopping the HAP server: %s", exc)
    finally:
        driver.loop.stop()


def _install_signal_handlers(driver: AccessoryDriver) -> None:
    """Register SIGINT/SIGTERM handlers that trigger a supervised shutdown.

    ``driver.loop`` is only touched when a signal actually fires, so this stays
    safe to call with a stand-in driver in tests.

    Only the *first* signal schedules a stop: ``AccessoryDriver.async_stop``
    tears down the advertiser, HTTP server, executor, and loop with no reentrancy
    guard, so a second SIGINT/SIGTERM (e.g. an impatient double Ctrl-C) must not
    schedule a second, concurrent ``_supervised_stop`` that would interleave with
    the first on the loop and touch half-torn-down state.
    """
    stopping = False

    def _handle(signum: int, _frame: object) -> None:
        nonlocal stopping
        if stopping:
            log.info("Received signal %d; shutdown already in progress.", signum)
            return
        stopping = True
        log.info("Received signal %d; shutting down the bridge.", signum)
        driver.loop.call_soon_threadsafe(
            driver.loop.create_task, _supervised_stop(driver)
        )

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)


def _close_hap_server(driver: AccessoryDriver) -> None:
    """Best-effort close of the HAP listening socket before the loop is closed.

    ``AccessoryDriver.async_start`` opens the TCP server *before* it registers
    the mDNS advertisement, and HAP-python does not unwind a partially-started
    driver if a later startup step fails. On that path the supervised start only
    stops the loop, so without this the listening socket would be leaked when the
    loop is closed. Closing the ``asyncio.Server`` directly is idempotent (a
    normal shutdown already closed it via ``async_stop``) and safe to call on a
    stopped-but-open loop, so it runs unconditionally on the teardown path.
    """
    server = getattr(getattr(driver, "http_server", None), "server", None)
    if server is not None:
        server.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hbridge",
        description="HomeKit bridge in Python (Homebridge-style)",
    )
    parser.add_argument(
        "config",
        nargs="?",
        default="config.yaml",
        help="Path to the configuration file (default: config.yaml)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--gen-pin",
        action="store_true",
        help="Print a random, valid HomeKit pairing PIN and exit",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.gen_pin:
        # Emit only the PIN on stdout (no logging preamble) so it can be piped
        # straight into an .env file or a secrets manager.
        print(generate_pin())
        return 0

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        config = load_config(args.config)
    except (FileNotFoundError, ConfigError, ValueError, KeyError) as exc:
        log.error("Configuration error: %s", exc)
        return 2

    try:
        driver = build_driver(config)
    except (ConfigError, ValueError, KeyError) as exc:
        log.error("Failed to build the bridge: %s", exc)
        return 2
    except OSError as exc:
        # Building the driver performs one piece of environment-dependent network
        # I/O: HAP-python's ``AccessoryDriver.__init__`` resolves the local address
        # via a UDP route lookup (``util.get_local_address`` connects a datagram
        # socket to 8.8.8.8). No listening socket is bound here -- the HAP server
        # port is only opened later by ``async_start`` at runtime, whose failure is
        # already handled as a restartable exit 1 by ``_run_driver``. Only a
        # transient routing/interface outage (the network still coming up) should
        # be treated as restartable: exit 1 so the systemd unit retries rather than
        # giving up via ``RestartPreventExitStatus=2``. Any other ``OSError`` (e.g.
        # ``EACCES`` from a plugin touching a protected path) is deterministic and
        # must exit 2, otherwise systemd would loop forever on an error a restart
        # cannot clear. (An unwritable ``persist_file`` directory is already
        # reclassified as a ``ConfigError`` above and stays exit 2.)
        if exc.errno in {
            errno.ENETUNREACH,
            errno.ENETDOWN,
            errno.EHOSTUNREACH,
            errno.EADDRNOTAVAIL,
        }:
            log.error("Failed to build the bridge (transient network): %s", exc)
            return 1
        log.exception("Unexpected OS error while building the bridge")
        return 2
    except SystemExit as exc:
        # A plugin (or a library it imports) calling ``sys.exit`` during setup
        # raises ``SystemExit``, which is a ``BaseException`` -- not caught by the
        # ``except Exception`` below. Left to propagate it would unwind out of
        # ``main`` and terminate the process with the plugin's own (possibly zero)
        # status, so a failed build would be reported as SUCCESS. Treat it as an
        # unrecoverable build failure and exit 2 instead. ``KeyboardInterrupt``
        # (the other notable ``BaseException``) is deliberately left to propagate.
        log.error("A plugin aborted the build via SystemExit: %s", exc)
        return 2
    except Exception:
        # Any other build/plugin-construction failure is deterministic and
        # unrecoverable (a plugin bug or an invalid accessory definition): a
        # restart cannot fix it. Log the full traceback and exit 2 so the systemd
        # unit's RestartPreventExitStatus=2 stops the service instead of looping
        # every RestartSec on an error a restart will only reproduce.
        log.exception("Unexpected error while building the bridge")
        return 2

    # Register SIGINT (interactive) and SIGTERM (service) handlers that trigger a
    # supervised shutdown, so the event loop always stops even if HAP cleanup
    # raises during teardown.
    _install_signal_handlers(driver)

    log.info("Starting bridge. Pair it in the Home app using the configured PIN.")
    try:
        startup_error = _run_driver(driver)
    finally:
        # Tear the platforms down while the loop is merely stopped (not yet
        # closed) so a plugin's teardown can still use it if needed, close the
        # HAP listening socket in case startup failed after it was opened, then
        # close the loop to release its file descriptors/executor.
        teardown_platforms(driver)
        _close_hap_server(driver)
        driver.loop.close()
        log.info("Bridge stopped.")
    return 1 if startup_error is not None else 0


if __name__ == "__main__":
    sys.exit(main())
