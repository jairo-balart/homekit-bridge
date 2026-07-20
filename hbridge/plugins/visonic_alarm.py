"""Visonic PowerMaster alarm plugin (Visonic-GO / BWA cloud API).

Exposes a HomeKit *Security System* accessory whose state is kept in sync with a
Visonic panel through the ``visonicalarm`` library (the same REST API used by
the mobile app). It is compatible with keeping the official PowerLink module
installed.

Design notes
------------
* All HomeKit characteristic mutations are marshalled onto the HAP-python event
  loop via :meth:`AccessoryDriver.loop.call_soon_threadsafe`; the blocking cloud
  I/O runs on a dedicated worker thread.
* Arm/disarm commands are *coalesced* (only the latest requested target is
  applied; an in-flight command's confirmation is abandoned as soon as a newer
  target is requested) and asynchronously *verified* by polling the returned
  Visonic process token. HomeKit acknowledges the write immediately (HAP has no
  "pending" state), so a command the panel rejects is surfaced by rolling the
  target characteristic back to the real state -- not by withholding the
  acknowledgement.
* A ``pending target`` guard prevents a poll that races a just-issued command
  from snapping the Home-app tile back to the previous state.
* Connectivity is reflected through the ``StatusFault`` characteristic: on any
  fault the last known state is retained (HomeKit always needs a current value)
  and the fault flag signals that it may be stale (and potentially unsafe).

HomeKit <-> Visonic mapping::

    HomeKit TargetState        ->  Visonic action
      0 STAY_ARM  (Home)       ->  arm_home
      1 AWAY_ARM  (Away)       ->  arm_away
      2 NIGHT_ARM (Night)      ->  arm_home / arm_away  (config: night_arm)
      3 DISARM    (Disarmed)   ->  disarm

    Visonic state              ->  HomeKit CurrentState
      DISARM / DISARMED        ->  3 DISARMED
      HOME / STAY / ARMED_HOME ->  0 STAY_ARM
      AWAY / ARMED_AWAY        ->  1 AWAY_ARM
      <triggered tokens>       ->  4 ALARM_TRIGGERED
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import idna
from pyhap.accessory import Accessory
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_ALARM_SYSTEM
from requests import RequestException as _RequestException
from visonic import alarm as visonic_alarm
from visonic import exceptions as visonic_exceptions

from ..config import ConfigError
from ..plugin import Platform, register_platform

# --- HomeKit SecuritySystem state constants ---
HK_STAY = 0
HK_AWAY = 1
HK_NIGHT = 2
HK_DISARMED = 3
HK_TRIGGERED = 4

# HomeKit target states the panel can actually be commanded into. TRIGGERED (4)
# is a current-state-only value, never a valid command target.
_COMMANDABLE_TARGETS = frozenset({HK_STAY, HK_AWAY, HK_NIGHT, HK_DISARMED})

# HomeKit StatusFault values.
FAULT_NONE = 0
FAULT_GENERAL = 1

# Visonic tokens that map to a settled HomeKit current state.
_ARMED_STATE_MAP = {
    "DISARM": HK_DISARMED,
    "DISARMED": HK_DISARMED,
    "HOME": HK_STAY,
    "STAY": HK_STAY,
    "ARMED_HOME": HK_STAY,
    "AWAY": HK_AWAY,
    "ARMED_AWAY": HK_AWAY,
}

# Transitional tokens (arming / exit-delay / entry-delay). While in one of these
# the panel has not settled yet, so we avoid overwriting the user's target.
_TRANSITIONAL_TOKENS = {
    "ARMING",
    "PENDING",
    "EXIT_DELAY",
    "ENTRY_DELAY",
    "EXIT",
    "ENTRY",
    "EXITDELAY",
    "ENTRYDELAY",
}

# Default tokens treated as "alarm triggered". Panels/providers differ, so this
# is overridable via the ``triggered_states`` config key.
_DEFAULT_TRIGGERED_TOKENS = {"ALARM", "TRIGGERED", "SIREN", "PANIC"}

# Upper bound for ``poll_interval``. ``threading.Event.wait`` converts its
# timeout to a C ``time_t`` and raises ``OverflowError`` for absurd values, so we
# reject anything above a day (86400 s) at config time rather than let the worker
# fault in a loop.
_MAX_POLL_INTERVAL = 86400

# Bounds for how long to wait out a temporary login block. The library reports
# the remaining time inside a ``LoginTemporaryBlockedError`` message (e.g. "44
# seconds remaining"), which we parse and honour in full so we never re-attempt
# while still blocked and prolong the throttle. A ``LoginAttemptsLimitReachedError``
# carries no window, so it uses a longer fixed cooldown before the worker tries
# again.
_LOGIN_BLOCK_DEFAULT_DELAY = 30
# Only an implausibly large or bogus reported window is clamped; a legitimate
# server-reported block (which can be several minutes) is honoured in full.
_LOGIN_BLOCK_MAX_DELAY = 3600
_LOGIN_LIMIT_COOLDOWN = 300
_LOGIN_BLOCK_SECONDS_RE = re.compile(r"(\d+)\s*second", re.IGNORECASE)


def _parse_login_block_delay(message: str) -> int:
    """Extract the remaining block time (seconds) from a throttling message.

    Falls back to :data:`_LOGIN_BLOCK_DEFAULT_DELAY` when the message carries no
    parseable duration, and clamps only an implausibly large value to
    :data:`_LOGIN_BLOCK_MAX_DELAY` so a bogus window can never stall the worker
    for absurd durations, while always honouring a realistic reported window.
    """
    match = _LOGIN_BLOCK_SECONDS_RE.search(message)
    if not match:
        return _LOGIN_BLOCK_DEFAULT_DELAY
    return max(1, min(int(match.group(1)), _LOGIN_BLOCK_MAX_DELAY))


def _login_throttle_delay(exc: BaseException) -> int:
    """Return how long to wait out a login-throttling exception.

    The wait is keyed off the exception *type*, not its message text, so the
    classification stays correct even if a future library revision changes the
    wording: a ``LoginTemporaryBlockedError`` (HTTP 420) reports a remaining
    window that we honour in full (falling back to a sane default only if the
    number is ever absent), while the windowless ``LoginAttemptsLimitReachedError``
    (HTTP 442) uses a longer fixed cooldown.
    """
    if isinstance(exc, visonic_exceptions.LoginTemporaryBlockedError):
        return _parse_login_block_delay(str(exc))
    return _LOGIN_LIMIT_COOLDOWN


# Visonic exceptions that indicate a permanent misconfiguration: retrying cannot
# help and may lock the account, so the worker stops and raises a fault.
_FATAL_EXCEPTIONS = (
    visonic_exceptions.WrongUsernameOrPasswordError,
    visonic_exceptions.WrongPanelSerialOrMasterUserCodeError,
    visonic_exceptions.PanelSerialIncorrectError,
    visonic_exceptions.PanelSerialRequiredError,
    visonic_exceptions.InvalidUserCodeError,
    visonic_exceptions.UserCodeIncorrectError,
    visonic_exceptions.UserCodeRequiredError,
    visonic_exceptions.AppIDRequiredError,
    visonic_exceptions.EmailRequiredError,
    visonic_exceptions.PasswordRequiredError,
    # A misconfigured REST API version can never succeed by retrying, so it
    # stops the worker instead of looping forever.
    visonic_exceptions.UnsupportedRestAPIVersionError,
    # Defensive: the library defines these but never raises them in practice (a
    # non-REST or otherwise wrong hostname instead surfaces either as a connection
    # error -- retried transiently within ``_call`` -- or, for a reachable host
    # that lacks the REST path, as an HTTP 404 -> ``NotFoundError``. A 404 raised
    # during setup is caught in ``connect`` and treated as a fatal configuration
    # error; a 404 during a later API call stays an unclassified ``Error`` that
    # ``_call`` surfaces immediately for the worker's reconnect loop to handle).
    # They are listed so that, should a future library version start raising them,
    # they are treated as fatal rather than retried indefinitely.
    visonic_exceptions.NotRestAPIError,
    visonic_exceptions.InvalidPanelIDError,
)

# Temporary cloud throttling: the account is briefly blocked after too many
# login attempts (HTTP 420 ``LoginTemporaryBlockedError``, which reports a
# window, or HTTP 442 ``LoginAttemptsLimitReachedError``, which does not). It
# clears on its own, so it must NOT be treated as fatal; the worker waits out a
# cooldown and recovers autonomously.
_LOGIN_THROTTLE_EXCEPTIONS = (
    visonic_exceptions.LoginTemporaryBlockedError,
    visonic_exceptions.LoginAttemptsLimitReachedError,
)

# Exceptions that mean the current session is stale and must be re-established.
_SESSION_EXCEPTIONS = (
    visonic_exceptions.SessionTokenError,
    visonic_exceptions.UnauthorizedError,
    visonic_exceptions.UserAuthRequiredError,
)

# Process-status tokens (from the arm/disarm process poll) considered terminal.
_PROCESS_SUCCESS = {"succeeded", "success", "completed", "done"}
_PROCESS_FAILURE = {"failed", "error", "rejected", "timeout"}


class FatalVisonicError(Exception):
    """Raised for permanent Visonic errors that must stop the worker."""


@dataclass(frozen=True)
class StateClassification:
    """Result of interpreting a Visonic partition state."""

    hk_state: int | None
    transitional: bool
    known: bool


def classify_state(
    state: str,
    status: str,
    triggered_tokens: set[str],
) -> StateClassification:
    """Classify raw Visonic ``state``/``status`` tokens into a HomeKit state."""
    # The upstream library copies ``state``/``status`` straight from the parsed
    # JSON without any type coercion, so a malformed cloud response could deliver
    # a non-string value here. Treat anything that is not a string as absent so a
    # bogus value is reported as an unknown (faulted) state rather than raising an
    # ``AttributeError`` on ``.upper()``.
    up_state = (state if isinstance(state, str) else "").upper()
    up_status = (status if isinstance(status, str) else "").upper()
    present = {token for token in (up_state, up_status) if token}

    if present & triggered_tokens:
        return StateClassification(HK_TRIGGERED, transitional=False, known=True)

    # A transition in progress (arming / exit-delay / entry-delay) takes
    # precedence over a settled mapping: the panel may already advertise the
    # pending armed state while still counting down, and treating it as settled
    # would flip the HomeKit display before the change actually completes.
    if present & _TRANSITIONAL_TOKENS:
        return StateClassification(None, transitional=True, known=True)

    for token in (up_state, up_status):
        if token in _ARMED_STATE_MAP:
            return StateClassification(
                _ARMED_STATE_MAP[token], transitional=False, known=True
            )

    return StateClassification(None, transitional=False, known=False)


class VisonicClient:
    """Thin, resilient wrapper around ``visonicalarm``.

    Intended to be driven from a single worker thread. It transparently
    re-authenticates on session expiry, classifies fatal vs. transient errors,
    and applies bounded exponential backoff on transient failures.
    """

    def __init__(
        self,
        hostname: str,
        app_id: str,
        panel_serial: str,
        user_email: str,
        user_password: str,
        user_code: str,
        partition: int,
        rest_version: str | None,
        logger: logging.Logger,
    ) -> None:
        # Coerce credentials to ``str`` at the boundary: even if a future caller
        # bypasses config validation, a numeric-looking code/password must never
        # reach the cloud API as a JSON number.
        self._hostname = str(hostname)
        self._app_id = str(app_id)
        self._panel_serial = str(panel_serial)
        self._email = str(user_email)
        self._password = str(user_password)
        self._user_code = str(user_code)
        self._partition = partition
        self._rest_version = rest_version
        self.log = logger
        self._alarm: visonic_alarm.Setup | None = None
        # Optional cooperative-cancellation hook so backoff sleeps abort promptly
        # on shutdown. Set via :meth:`set_stop_event`.
        self._stop: threading.Event | None = None

    def set_stop_event(self, stop: threading.Event) -> None:
        """Share the worker's stop event so retries can be interrupted."""
        self._stop = stop

    def _interruptible_sleep(self, delay: float) -> bool:
        """Sleep up to ``delay`` seconds; return True if stop was requested."""
        if self._stop is not None:
            return self._stop.wait(delay)
        time.sleep(delay)
        return False

    # -- Connection ----------------------------------------------------
    def connect(self) -> None:
        """Authenticate and log in to the panel.

        The live client is only published on ``self`` once every step has
        succeeded, so a failed attempt never leaves a half-initialised session.
        Permanent authentication/configuration errors are raised as
        :class:`FatalVisonicError` so callers (including the connect-retry loop)
        stop immediately instead of hammering the cloud and locking the account.
        """
        alarm: visonic_alarm.Setup | None = None
        try:
            # ``Setup.__init__`` creates the API object (and its
            # ``requests.Session``) and then performs a network round-trip: it
            # fetches the panel's supported REST versions via ``get_version_info``
            # and selects one. Passing ``api_version`` folds that selection into
            # construction, so no separate ``set_rest_version`` call is needed
            # afterwards. Because the round-trip can fail (a transient network
            # error, or ``UnsupportedRestAPIVersionError`` for an unknown version)
            # *after* the session is created, we build the instance via
            # ``__new__`` first: a failing ``__init__`` then still leaves us
            # holding the partially-initialised object whose session we can close
            # deterministically instead of leaking it until garbage collection.
            api_version = str(self._rest_version) if self._rest_version else "latest"
            setup_factory: Any = visonic_alarm.Setup
            if inspect.isclass(setup_factory):
                # Allocate first, then run ``__init__`` separately: if the
                # constructor's REST-version round-trip raises, ``alarm`` still
                # references the partially-initialised instance so the ``except``
                # branches below can close its session deterministically.
                alarm = cast(Any, setup_factory.__new__(setup_factory))
                alarm.__init__(self._hostname, self._app_id, api_version=api_version)
            else:
                # Test doubles patch ``Setup`` with a plain callable factory.
                alarm = setup_factory(
                    self._hostname, self._app_id, api_version=api_version
                )
            # authenticate()/panel_login() normally *raise* a specific fatal
            # exception on rejection (bad credentials, wrong panel serial or user
            # code) which is caught below. As defence in depth we also treat a
            # falsy return as a rejection: the library returns False on the rare
            # non-error, non-200 response, which we must never retry blindly.
            if not alarm.authenticate(self._email, self._password):
                raise FatalVisonicError(
                    "Visonic authentication was rejected (check email/password)"
                )
            if not alarm.panel_login(self._panel_serial, self._user_code):
                raise FatalVisonicError(
                    "Visonic panel login was rejected (check panel serial/user code)"
                )
        except _FATAL_EXCEPTIONS as exc:
            # Close the half-open session before surfacing a fatal error so its
            # pooled sockets are not leaked until garbage collection.
            self._close_session(alarm)
            raise FatalVisonicError(str(exc)) from exc
        except visonic_exceptions.NotFoundError as exc:
            # A 404 during setup means the host is reachable but does not serve
            # the Visonic REST API at the expected path (the ``Setup.__init__``
            # version-discovery round-trip, or the auth/login endpoints) -- almost
            # always a wrong ``hostname``. Retrying cannot fix a misconfiguration,
            # so surface it as fatal with an actionable message instead of letting
            # the worker's reconnect loop hammer a dead endpoint forever.
            self._close_session(alarm)
            raise FatalVisonicError(
                f"Visonic REST API not found at '{self._hostname}' (HTTP 404); "
                "check the configured hostname"
            ) from exc
        except visonic_exceptions.NotAllowedError as exc:
            # HTTP 403 error 10010 ("NotAllowed") during authentication or panel
            # login is a permanent authorization denial (the account or app is
            # not permitted to access this panel), not a transient failure: the
            # cloud returns the same 403 for identical credentials, so retrying
            # only hammers the endpoint and risks tripping the login throttle or
            # locking the account. Surface it as fatal with an actionable message,
            # mirroring the NotFoundError handling above. It is caught here (in
            # ``connect``) rather than added to the global ``_FATAL_EXCEPTIONS``
            # so that an operation-level refusal during a later API call is not
            # forced to terminate the worker.
            self._close_session(alarm)
            raise FatalVisonicError(
                "Visonic denied access (HTTP 403 NotAllowed); the account or app "
                "is not permitted to access this panel -- check the credentials "
                "and app authorization"
            ) from exc
        except json.JSONDecodeError as exc:
            # The endpoint returned a body the library could not parse as JSON.
            # ``visonicalarm`` decodes even error responses as JSON *before* mapping
            # the HTTP status (visonic/core.py), so a non-JSON body surfaces here as
            # a ``JSONDecodeError`` with the status already lost -- and it is not
            # recoverable from the exception (its ``__context__`` chains to the JSON
            # scanner's internal ``StopIteration``, not the ``HTTPError``). A non-JSON
            # body during connect can mean a wrong ``hostname`` (a permanent HTML 404)
            # *or* a transient cloud-edge outage (an HTML 5xx from a CDN/load
            # balancer), which are indistinguishable once the status is gone. We
            # therefore keep this in the *transient* class -- re-raised for the
            # reconnect loop to retry with backoff -- rather than fatal: riding out a
            # cloud blip is preferred over permanently stopping the bridge, and a
            # genuine misconfiguration is still surfaced (with the hint below) on
            # every retry. Close the half-open session before re-raising.
            self._close_session(alarm)
            self.log.warning(
                "Visonic endpoint at '%s' returned a non-JSON response during "
                "connect (verify the hostname if this persists): %s",
                self._hostname,
                exc,
            )
            raise
        except BaseException:
            # Any other failure (throttling, transient, cancellation) also leaves
            # a live session that must be released before it is re-raised.
            self._close_session(alarm)
            raise
        self._alarm = alarm
        self.log.info("Connected to Visonic panel %s", self._panel_serial)

    def close(self) -> None:
        """Release the underlying session on shutdown (best effort)."""
        self._close_session()
        self._alarm = None

    def reset(self) -> None:
        """Drop the session so the next call transparently re-authenticates."""
        self._close_session()
        self._alarm = None

    def _close_session(self, alarm: visonic_alarm.Setup | None = None) -> None:
        """Best-effort close of the library's internal ``requests.Session``.

        ``visonicalarm`` keeps a private ``requests.Session`` (with a connection
        pool) on its API object but exposes no ``close()``; dropping the Setup
        reference alone would leak the pooled sockets until garbage collection.
        Reaching into the (name-mangled) attribute is defensive and tolerant of
        the library changing shape. When ``alarm`` is omitted the live session
        (``self._alarm``) is closed.
        """
        alarm = alarm if alarm is not None else self._alarm
        if alarm is None:
            return
        try:
            session = getattr(alarm.api, "_API__session", None)
            if session is not None:
                session.close()
        except Exception:  # pragma: no cover - purely best-effort cleanup
            pass

    def _ensure(self) -> visonic_alarm.Setup:
        if self._alarm is None:
            self.connect()
        alarm = self._alarm
        if alarm is None:  # pragma: no cover - connect() always sets it
            raise RuntimeError("Visonic client failed to initialise")
        return alarm

    def _call(self, func_name: str, *args: Any) -> Any:
        """Invoke a panel method, classifying errors and re-authenticating.

        Fatal errors raise :class:`FatalVisonicError`. Session errors trigger a
        single transparent re-authentication. Transient errors are retried with
        backoff. The final failure is re-raised for the worker to handle.
        """
        last_exc: BaseException | None = None
        for attempt in range(1, 4):
            try:
                alarm = self._ensure()
                return getattr(alarm, func_name)(*args)
            except _FATAL_EXCEPTIONS as exc:
                # Drop the session so a fatal operational error doesn't leave the
                # pooled sockets open after the worker stops.
                self.reset()
                raise FatalVisonicError(str(exc)) from exc
            except _SESSION_EXCEPTIONS as exc:
                self.reset()
                last_exc = exc
                if attempt < 3:
                    self.log.warning(
                        "Visonic session invalid (%s); re-authenticating "
                        "(attempt %d/3)",
                        type(exc).__name__,
                        attempt,
                    )
                    # Briefly back off before re-authenticating so a flapping
                    # session (or proxy) cannot fire three rapid logins and itself
                    # trip the cloud's login throttle. Abort promptly on shutdown.
                    if self._interruptible_sleep(min(2**attempt, 8)):
                        break
                else:
                    self.log.warning(
                        "Visonic session invalid (%s); giving up after 3 attempts",
                        type(exc).__name__,
                    )
            except _LOGIN_THROTTLE_EXCEPTIONS as exc:
                # The cloud has throttled logins (temporary block or attempts
                # limit). Backing off by the usual few seconds would just burn
                # attempts, so we wait the reported/appropriate cooldown instead.
                delay = _login_throttle_delay(exc)
                if attempt < 3:
                    self.log.warning(
                        "Visonic login throttled (%s); waiting %ds before "
                        "retrying (attempt %d/3)",
                        type(exc).__name__,
                        delay,
                        attempt,
                    )
                else:
                    self.log.warning(
                        "Visonic login throttled (%s); waiting out the %ds "
                        "cooldown before giving up after 3 attempts",
                        type(exc).__name__,
                        delay,
                    )
                self.reset()
                last_exc = exc
                # Always wait the full cooldown -- even after the final attempt,
                # before re-raising. A throttle can surface to a caller that
                # swallows it and merely reschedules the next poll (``_refresh``
                # -> the worker's ``poll_interval``); returning control without
                # waiting would let that next login fire while still blocked and
                # extend the throttle -- the very thing the cooldown avoids.
                # Abort promptly on shutdown.
                if self._interruptible_sleep(delay):
                    break
            except (
                visonic_exceptions.ConnectionTimeoutError,
                visonic_exceptions.PanelNotConnectedError,
                _RequestException,
            ) as exc:
                self.reset()
                last_exc = exc
                # Back off before another attempt, but not after the last one,
                # and abort immediately if a shutdown was requested.
                if attempt < 3:
                    self.log.warning(
                        "Transient Visonic error talking to the cloud (%s); "
                        "retrying (attempt %d/3)",
                        type(exc).__name__,
                        attempt,
                    )
                    if self._interruptible_sleep(min(2**attempt, 8)):
                        break
                else:
                    self.log.warning(
                        "Transient Visonic error talking to the cloud (%s); "
                        "giving up after 3 attempts",
                        type(exc).__name__,
                    )
            except visonic_exceptions.Error:
                # Unknown library error: surface it rather than hide it.
                self.reset()
                raise
            except (TypeError, json.JSONDecodeError, KeyError, IndexError) as exc:
                # The library can hand back a malformed cloud response: it
                # subscripts a body (e.g. ``['process_token']``) that is ``None``
                # on a non-200 with no error body (``TypeError``), tries to
                # ``json.loads`` a non-JSON 4xx error body (``JSONDecodeError``,
                # a ``ValueError``), or reads a key/index that a 200 body omits
                # (``KeyError`` on ``res['user_token']``/``status['partitions']``,
                # ``IndexError`` on ``api['extras'][0]``). All mean "the cloud
                # returned garbage", so route them through the same reset/backoff
                # path as a transient failure instead of letting them escape
                # unclassified (which would wrongly revert a HomeKit command).
                # Edge case: a 420 (throttle) whose body lacks ``extras`` makes the
                # library raise ``IndexError`` here rather than
                # ``LoginTemporaryBlockedError``, so it degrades to this shorter
                # transient backoff instead of the throttle cooldown -- acceptable,
                # as a malformed throttle body is a cloud-side contract violation.
                self.reset()
                last_exc = exc
                if attempt < 3:
                    self.log.warning(
                        "Malformed Visonic response (%s); retrying (attempt %d/3)",
                        type(exc).__name__,
                        attempt,
                    )
                    if self._interruptible_sleep(min(2**attempt, 8)):
                        break
                else:
                    self.log.warning(
                        "Malformed Visonic response (%s); giving up "
                        "after 3 attempts",
                        type(exc).__name__,
                    )
        assert last_exc is not None
        raise last_exc

    # -- Reads ---------------------------------------------------------
    def get_status(self) -> Any:
        return self._call("get_status")

    def get_process_status(self, token: str) -> Any:
        return self._call("get_process_status", token)

    # -- Commands ------------------------------------------------------
    def arm_away(self) -> str:
        return cast(str, self._call("arm_away", self._partition))

    def arm_home(self) -> str:
        return cast(str, self._call("arm_home", self._partition))

    def disarm(self) -> str:
        return cast(str, self._call("disarm", self._partition))


class VisonicAlarmAccessory(Accessory):
    """HomeKit SecuritySystem accessory backed by a Visonic panel."""

    category = CATEGORY_ALARM_SYSTEM

    def __init__(
        self,
        driver: AccessoryDriver,
        name: str,
        client: VisonicClient,
        poll_interval: int,
        night_arm: str,
        partition: int,
        triggered_tokens: set[str],
        logger: logging.Logger,
        serial: str,
        firmware: str,
        process_success_tokens: set[str] | None = None,
        process_failure_tokens: set[str] | None = None,
    ) -> None:
        super().__init__(driver, name)
        self.client = client
        self.poll_interval = max(5, int(poll_interval))
        self.night_arm = night_arm
        self.partition = partition
        self.triggered_tokens = triggered_tokens
        self.process_success_tokens = (
            process_success_tokens
            if process_success_tokens is not None
            else set(_PROCESS_SUCCESS)
        )
        self.process_failure_tokens = (
            process_failure_tokens
            if process_failure_tokens is not None
            else set(_PROCESS_FAILURE)
        )
        self.log = logger
        # Grace window after issuing a command during which polls must not
        # overwrite the user's requested target.
        self._pending_grace = max(60, self.poll_interval * 3)
        self._multi_partition_warned = False
        # Set when a read detects an ambiguous ``partition: -1`` on a panel that
        # exposes more than one partition. In that case a read only reflects one
        # area while a command would act on *all* of them, so commands are
        # refused until the operator pins a specific partition.
        self._multi_partition_blocked = False

        # ``firmware_revision`` is the HAP *accessory* firmware, i.e. the version
        # of this bridge plugin implementing the accessory, not the panel's own
        # firmware (which the cloud API does not reliably expose).
        self.set_info_service(
            manufacturer="Visonic",
            model="PowerMaster",
            serial_number=serial,
            firmware_revision=firmware,
        )

        serv = self.add_preload_service("SecuritySystem", chars=["StatusFault"])
        # Advertise "disarmed" until the first successful poll rather than the
        # HAP default of 0 ("stay/home"), which would otherwise misrepresent an
        # unknown panel as armed in the Home app.
        self.char_current = serv.configure_char(
            "SecuritySystemCurrentState", value=HK_DISARMED
        )
        self.char_target = serv.configure_char(
            "SecuritySystemTargetState",
            value=HK_DISARMED,
            setter_callback=self._on_target_set,
        )
        self.char_fault = serv.configure_char("StatusFault", value=FAULT_GENERAL)

        # Command coalescing: only the most recent requested target is kept.
        self._command_lock = threading.Lock()
        self._command_value: int | None = None
        self._command_event = threading.Event()
        # Monotonic generation of the latest HomeKit target intent, bumped on the
        # HAP loop (its sole writer) by every HomeKit write. A poll snapshots it
        # before reading the panel and only publishes its reconciled target if the
        # snapshot still matches, so a target update a poll scheduled from an
        # earlier status snapshot cannot execute on the loop *after* a HomeKit
        # write and snap the tile back off the user's fresh request.
        self._target_gen = 0

        self._pending_target: int | None = None
        self._pending_deadline = 0.0
        # A target requested before the first successful poll (panel unreachable)
        # is stored here and re-issued automatically on the first successful sync,
        # so an early arm/disarm is honoured rather than silently dropped.
        self._deferred_target: int | None = None
        # Worker-owned mirrors of the characteristic values. The worker thread
        # reads these instead of ``char.value`` so it never races the HAP event
        # loop, which owns the characteristics (see ``_set_current``/``_set_target``).
        self._current_hk = HK_DISARMED
        self._target_hk = HK_DISARMED
        # The last valid target committed before the current in-flight command.
        # When a failed command must be reverted while the panel is TRIGGERED
        # (state 4, which is invalid as a *target*), we fall back to this instead
        # of leaving the Home app tile stuck on the rejected request.
        self._prev_target_hk = HK_DISARMED
        # ``True`` once the panel state has been read successfully at least once.
        # Guards against reverting the target to a fabricated default before we
        # have any real state to fall back on, and against commanding the panel
        # before its partition topology is known.
        self._synced = False
        # Set once the worker has stopped on a fatal, unrecoverable error. While
        # true, a HomeKit target write cannot be executed (no worker consumes it),
        # so ``_on_target_set`` reverts the tile instead of queueing a command
        # nothing will ever apply.
        self._worker_failed = False

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._unknown_state_logged: str | None = None
        # Latch for the "unresolved partition" log lines below (pinned partition
        # absent, or ``partition: -1`` on a panel that reports none). Like
        # ``_unknown_state_logged`` and ``_multi_partition_warned``, it suppresses
        # re-logging the same persistent misconfiguration on every poll.
        self._partition_unresolved_logged: str | None = None
        # Let backoff sleeps inside the client abort promptly on shutdown.
        self.client.set_stop_event(self._stop)

    # -- Lifecycle (invoked by the HAP-python driver) ------------------
    async def run(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        # Clear a stop flag left set by a previous stop()/request_stop() so the
        # worker is genuinely restartable within the same process instead of
        # exiting immediately on its first connect check.
        self._stop.clear()
        # A restart cannot trust a topology confirmed before the previous stop
        # (the panel may have gained/lost a partition in the meantime), so drop
        # the confirmation flags and let the first command re-poll before acting.
        self._synced = False
        self._multi_partition_blocked = False
        self._multi_partition_warned = False
        self._partition_unresolved_logged = None
        # A restart re-launches the worker, so clear any terminal-fault latch from
        # a previous lifecycle; otherwise the restarted worker's writes would be
        # wrongly reverted as if it were still dead.
        self._worker_failed = False
        # A target deferred or in-flight before the previous stop belongs to that
        # finished lifecycle; drop the stale command/target state so a restart
        # starts clean instead of silently replaying old HomeKit intent once the
        # panel re-syncs.
        self._deferred_target = None
        self._pending_target = None
        self._pending_deadline = 0.0
        with self._command_lock:
            self._command_value = None
            self._command_event.clear()
        self._thread = threading.Thread(
            target=self._worker, name="visonic-worker", daemon=True
        )
        self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        self._command_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            await self.driver.async_add_job(thread.join, 10)
        self._close_if_stopped(thread)

    def request_stop(self) -> None:
        """Synchronous stop used by the platform teardown hook (idempotent)."""
        self._stop.set()
        self._command_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=10)
        self._close_if_stopped(thread)

    def _close_if_stopped(self, thread: threading.Thread | None) -> None:
        # Only close the session here once the worker has actually stopped:
        # closing it while a request is still in flight (the join timed out) would
        # race the daemon worker's own socket. If it did not stop in time we skip
        # the close here; the worker itself closes the session from its ``finally``
        # once the in-flight request returns and it exits.
        if thread is None or not thread.is_alive():
            self.client.close()

    # -- HomeKit callback (runs on the HAP event loop) -----------------
    def _on_target_set(self, value: int) -> None:
        self.log.info("HomeKit requested target state: %s", value)
        # Mark that HomeKit intent changed *before* touching the command state, so
        # a target update a concurrent poll scheduled from an earlier status
        # snapshot is dropped by its generation guard instead of executing later on
        # the loop and snapping the tile back off this fresh request. Runs on the
        # HAP loop, the sole writer of ``_target_gen``.
        self._target_gen += 1
        # Decide under the command lock so a worker latching ``_worker_failed`` as
        # it dies (see ``_fail_worker``) cannot interleave between this check and
        # the enqueue and leave an unexecutable command queued for a dead worker.
        with self._command_lock:
            rejected = self._worker_failed
            if not rejected:
                self._command_value = value
                self._command_event.set()
        if rejected:
            # The worker has stopped on a fatal, unrecoverable error, so no command
            # can ever be issued. pyhap has already moved the target characteristic
            # to ``value``; queueing it would leave the tile advertising a state the
            # panel will never reach. Revert the tile to the last known state and
            # tell the user to fix the configuration and restart.
            self.log.warning(
                "Ignoring HomeKit target %s: the Visonic worker has stopped on a "
                "fatal error. Fix the configuration and restart the bridge.",
                value,
            )
            self._revert_target(force=True)

    def _take_command(self) -> int | None:
        with self._command_lock:
            value = self._command_value
            self._command_value = None
            self._command_event.clear()
        return value

    def _fail_worker(self) -> None:
        """Latch the terminal-fault state and reconcile HomeKit after a fatal error.

        Runs on the worker thread as it exits for good. Latching ``_worker_failed``
        and discarding any queued command happen together under ``_command_lock``
        so a HomeKit write racing with this exit cannot slip an unexecutable command
        past ``_on_target_set`` (which checks the flag under the same lock): a write
        that lands first is discarded here, and one that lands after sees the flag
        and reverts itself. The forced revert then reconciles the tile to the real
        state, covering both a command that failed fatally and one queued moments
        before the worker died. Idempotent: only the first call reverts.
        """
        with self._command_lock:
            if self._worker_failed:
                return
            self._worker_failed = True
            self._command_value = None
            self._command_event.clear()
        self._revert_target(force=True)

    # -- Thread-safe characteristic updates ----------------------------
    def _set_char(
        self, char: Any, value: int, guard: Callable[[], bool] | None = None
    ) -> None:
        # Compare *and* set on the event loop so the worker thread never reads a
        # characteristic value that the loop may be mutating concurrently. Guard
        # against a loop that is already closing during shutdown.
        loop = self.driver.loop
        if loop.is_closed():
            return

        def _apply() -> None:
            # ``guard`` (evaluated on the loop) lets a caller drop a now-stale
            # update whose intent was superseded after it was scheduled.
            if guard is not None and not guard():
                return
            if char.value != value:
                char.set_value(value)

        # The loop can be closed between the guard above and this call; treat a
        # RuntimeError as a benign shutdown race and drop the update.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_apply)

    def _set_current(self, state: int) -> None:
        """Update the current-state characteristic and the worker-owned mirror."""
        self._current_hk = state
        self._set_char(self.char_current, state)

    def _set_target(self, state: int, guard: Callable[[], bool] | None = None) -> None:
        """Update the target-state characteristic and the worker-owned mirror.

        The worker-owned ``_target_hk`` mirror is always updated (it records the
        last target the worker acted on, for command bookkeeping); only the
        characteristic publish honours ``guard``, so a caller can update the
        mirror while dropping a now-stale tile write whose intent was superseded
        after it was scheduled onto the loop.
        """
        self._target_hk = state
        self._set_char(self.char_target, state, guard=guard)

    def _set_fault(self, faulted: bool) -> None:
        self._set_char(self.char_fault, FAULT_GENERAL if faulted else FAULT_NONE)

    # -- Worker thread -------------------------------------------------
    def _worker(self) -> None:
        try:
            if not self._connect_with_retry():
                return
            next_poll = 0.0
            # Bounded backoff between *successive* worker-level failures. Without
            # it, a deterministic post-connect error (e.g. a future library shape
            # change that makes ``_refresh`` raise every cycle) would loop reset →
            # reconnect (a full re-authenticate) → next_poll=0 → fail with no
            # delay, a re-auth storm that can itself trip the cloud's login
            # throttle. A healthy cycle resets it to zero.
            fault_backoff = 0.0
            while not self._stop.is_set():
                try:
                    timeout = max(0.0, next_poll - time.monotonic())
                    triggered = self._command_event.wait(timeout=timeout)
                    if self._stop.is_set():
                        break
                    if triggered:
                        value = self._take_command()
                        if value is not None:
                            self._apply_target(value)
                        next_poll = 0.0
                        fault_backoff = 0.0
                        continue
                    self._refresh()
                    next_poll = time.monotonic() + self.poll_interval
                    fault_backoff = 0.0
                except FatalVisonicError as exc:
                    self.log.error("Fatal Visonic error, stopping worker: %s", exc)
                    self._set_fault(True)
                    self._fail_worker()
                    return
                except Exception:
                    self.log.exception(
                        "Unexpected error in Visonic worker; will reconnect"
                    )
                    self._set_fault(True)
                    self.client.reset()
                    # Losing the connection means the last poll's topology view is
                    # no longer confirmed, so drop the confirmation flags just like
                    # every _refresh failure path does. This forces _apply_target to
                    # re-poll (and thus defer or refuse) rather than command against
                    # a topology that may have changed across the reconnect.
                    self._synced = False
                    self._multi_partition_blocked = False
                    self._multi_partition_warned = False
                    self._partition_unresolved_logged = None
                    if not self._connect_with_retry():
                        return
                    # Space out repeated failures (see ``fault_backoff`` above),
                    # aborting promptly if a shutdown is requested during the wait.
                    fault_backoff = min(fault_backoff * 2 or 5.0, 120.0)
                    if self._stop.wait(fault_backoff):
                        return
                    next_poll = 0.0
        finally:
            # The worker owns the client's HTTP session, so it closes it here on
            # every exit path. This releases the session even when a shutdown's
            # join timed out and ``_close_if_stopped`` deliberately skipped the
            # external close to avoid racing an in-flight request: once that
            # request returns and the loop exits, the owning thread reclaims the
            # session itself. ``close()`` is idempotent, so a later redundant
            # external close is harmless.
            self.client.close()

    def _connect_with_retry(self) -> bool:
        """Return True once connected, False if stopped or a fatal error occurs."""
        delay = 5
        while not self._stop.is_set():
            try:
                self.client.connect()
                return True
            except FatalVisonicError as exc:
                self.log.error(
                    "Fatal Visonic configuration error (%s); not retrying. "
                    "Fix the configuration and restart.",
                    exc,
                )
                self._set_fault(True)
                self._fail_worker()
                return False
            except _LOGIN_THROTTLE_EXCEPTIONS as exc:
                # The account is temporarily throttled by the cloud. Wait out the
                # reported window instead of hammering it with the generic
                # backoff (which would extend the block); the generic backoff is
                # left untouched for the next genuine connection error.
                cooldown = _login_throttle_delay(exc)
                self.log.warning(
                    "Visonic login throttled (%s); waiting %ds before reconnecting",
                    type(exc).__name__,
                    cooldown,
                )
                self._set_fault(True)
                if self._stop.wait(cooldown):
                    return False
            except Exception as exc:
                self.log.error(
                    "Could not connect to Visonic (%s: %s). Retrying in %ds",
                    type(exc).__name__,
                    exc,
                    delay,
                )
                self._set_fault(True)
                if self._stop.wait(delay):
                    return False
                delay = min(delay * 2, 120)
        return False

    def _select_partition(self, status: Any) -> Any:
        partitions = status.partitions or []
        if self.partition == -1:
            if len(partitions) > 1:
                # Reading reflects a single area (partitions[0]) but an arm/disarm
                # command with partition -1 acts on *every* partition. Displaying
                # one state while silently commanding all of them is unsafe, so we
                # refuse to operate until the operator pins a specific partition.
                self._multi_partition_blocked = True
                if not self._multi_partition_warned:
                    self.log.error(
                        "Panel exposes %d partitions but 'partition' is -1. "
                        "A command would arm/disarm ALL partitions while the "
                        "accessory can only display one, so commands are "
                        "refused. Set 'partition' to a specific id (available: "
                        "%s).",
                        len(partitions),
                        [getattr(p, "id", "?") for p in partitions],
                    )
                    self._multi_partition_warned = True
                return None
            self._multi_partition_blocked = False
            self._multi_partition_warned = False
            return partitions[0] if partitions else None
        self._multi_partition_blocked = False
        self._multi_partition_warned = False
        for part in partitions:
            if part.id == self.partition:
                return part
        return None

    def _refresh(self, reconcile_target: bool = True) -> None:
        # Snapshot the HomeKit target-intent generation *before* reading the panel
        # so any HomeKit write that lands during or after this (possibly slow)
        # read bumps past the snapshot and causes the reconciled target below to
        # be dropped rather than overwriting the user's fresh request.
        intent_gen = self._target_gen
        try:
            status = self.client.get_status()
        except FatalVisonicError:
            raise
        except Exception as exc:
            self.log.warning(
                "Could not read the panel state (%s: %s)",
                type(exc).__name__,
                exc,
            )
            # Topology/state are no longer confirmed: force the next command to
            # re-establish them (via _apply_target's own poll) rather than trust a
            # stale ``_multi_partition_blocked`` flag that _select_partition did
            # not get to refresh this cycle. Both are cleared together so a command
            # is deferred (and later replayed) instead of being wrongly refused on
            # a stale block or issued on a stale "all clear".
            self._synced = False
            self._multi_partition_blocked = False
            self._set_fault(True)
            return

        if getattr(status, "connected", True) is not True:
            self.log.warning(
                "Visonic server reports the panel is not connected (or returned a "
                "malformed connectivity value); marking accessory faulted"
            )
            # As above: we returned before _select_partition, so the partition
            # topology this cycle is unknown. Drop both the synced flag and the
            # (now stale) multi-partition block so a command is deferred until a
            # fresh poll re-evaluates the topology, rather than issued on a stale
            # single-partition view or refused on a stale multi-partition one.
            self._synced = False
            self._multi_partition_blocked = False
            self._set_fault(True)
            return

        part = self._select_partition(status)
        if part is None:
            if self._multi_partition_blocked:
                # _select_partition already logged (once) why commands are
                # refused; the panel *did* report partitions, so don't emit the
                # misleading "no partitions" warning below on every poll.
                pass
            elif self.partition == -1:
                # Persistent condition (a panel that reports no partitions), so
                # log only on transition to avoid per-poll spam, matching the
                # ``_unknown_state_logged`` / ``_multi_partition_warned`` latches.
                if self._partition_unresolved_logged != "no-partitions":
                    self.log.warning("Panel reported no partitions")
                    self._partition_unresolved_logged = "no-partitions"
            else:
                available = [p.id for p in (status.partitions or [])]
                # A pinned partition id that is absent is almost always a
                # permanent typo, so log once per distinct (id, available-set)
                # signature rather than on every poll.
                signature = f"missing:{self.partition}:{available}"
                if self._partition_unresolved_logged != signature:
                    self.log.error(
                        "Configured partition %d not found on the panel; "
                        "available: %s",
                        self.partition,
                        available,
                    )
                    self._partition_unresolved_logged = signature
            # No usable partition was resolved this cycle, so the topology is not
            # confirmed for commanding; require a fresh successful poll first.
            self._synced = False
            self._set_fault(True)
            return

        cls = classify_state(
            part.state, getattr(part, "status", ""), self.triggered_tokens
        )

        if not cls.known:
            raw = f"{part.state!r}/{getattr(part, 'status', '')!r}"
            if raw != self._unknown_state_logged:
                self.log.warning("Unmapped Visonic state: %s", raw)
                self._unknown_state_logged = raw
            self._set_fault(True)
            return

        # Recovered to a mapped state: forget the last unmapped token so a later
        # recurrence is logged again instead of being silently suppressed.
        self._unknown_state_logged = None
        # A usable partition resolved, so clear the unresolved-partition latch so
        # a later recurrence is logged again instead of being suppressed.
        self._partition_unresolved_logged = None
        self._set_fault(False)
        self._synced = True

        if cls.transitional:
            # Panel is arming/entry/exit-delay; keep the current display and let
            # the pending-target guard hold the user's requested target. Any
            # deferred target is left queued until the panel settles into a
            # stable state on a later poll.
            self.log.debug(
                "Transitional Visonic state: %s/%s",
                part.state,
                getattr(part, "status", ""),
            )
            return

        hk_state = cls.hk_state
        assert hk_state is not None

        # Reflect the freshly-read state immediately, before acting on any
        # deferred target, so CurrentState is never left stale for a whole poll
        # interval and a failed _apply_target reverts to the correct value.
        self._set_current(hk_state)

        # Panel is reachable again: re-issue any target the user requested while
        # it was unreachable, honouring the earlier command instead of dropping
        # it. The deferred slot is only armed on the normal polling path.
        if reconcile_target and self._deferred_target is not None:
            target = self._deferred_target
            self._deferred_target = None
            if self._command_event.is_set():
                # A newer HomeKit command is already queued; it supersedes the
                # deferred one, so drop the stale target and let the worker apply
                # the fresh command on its next iteration.
                self.log.info(
                    "Discarding deferred target %s; a newer command is queued",
                    target,
                )
            else:
                self.log.info("Panel reachable; issuing the deferred target %s", target)
                self._apply_target(target)
            return

        # Skip target reconciliation if a fresh HomeKit command is already queued:
        # this poll's result is older than the user's new intent, so let the
        # worker process the command rather than snapping the tile back here.
        if reconcile_target and not self._command_event.is_set():
            self._reconcile_target(hk_state, intent_gen)

    def _reconcile_target(self, hk_state: int, intent_gen: int) -> None:
        now = time.monotonic()
        if self._pending_target is not None:
            expected = self._expected_physical_state(self._pending_target)
            if hk_state == expected:
                # The panel reached the state our command asked for. Clear the
                # guard but keep the user's target intact (e.g. NIGHT, whose
                # physical state is HOME/AWAY), instead of overwriting it below.
                self._pending_target = None
                return
            if now > self._pending_deadline:
                self._pending_target = None
            else:
                # A command is still in flight; do not fight the user's intent.
                return

        # No command pending: reflect changes made outside HomeKit, but never
        # override the target while triggered.
        if hk_state == HK_TRIGGERED:
            return
        # NIGHT has no dedicated panel mode: it physically arms HOME/AWAY. When
        # the panel reports that expected physical state, the user's NIGHT intent
        # is still being honoured, so keep it instead of downgrading the tile to
        # HOME/AWAY on the next poll.
        if self._target_hk == HK_NIGHT and hk_state == self._expected_physical_state(
            HK_NIGHT
        ):
            return
        # Publish the poll-observed target under a generation guard: if a HomeKit
        # write landed after this poll snapshotted ``intent_gen`` (or queued a
        # command), the loop drops this now-stale value instead of snapping the
        # tile off the user's fresh request until the worker can re-assert it. The
        # worker-owned mirror is still updated so command bookkeeping stays
        # consistent; only the characteristic publish is guarded.
        self._target_hk = hk_state
        self._set_char(
            self.char_target,
            hk_state,
            guard=lambda: (
                not self._command_event.is_set() and self._target_gen == intent_gen
            ),
        )

    def _expected_physical_state(self, target: int) -> int:
        """Physical current-state the panel settles on for a HomeKit target.

        NIGHT has no dedicated panel mode, so it maps to HOME or AWAY depending
        on ``night_arm``; every other target settles on itself.
        """
        if target == HK_NIGHT:
            return HK_AWAY if self.night_arm == "away" else HK_STAY
        return target

    def _apply_target(self, value: int) -> None:
        # Reject a value HomeKit should never issue as a target (e.g. TRIGGERED, or
        # anything outside the commandable set) before any network I/O or state
        # publish: there is no panel command for it, so issue nothing and leave the
        # tile on the real state.
        if value not in _COMMANDABLE_TARGETS:
            self.log.warning("Unsupported target state: %s", value)
            self._revert_target()
            return
        # Determine the panel's partition topology before issuing any command:
        # with ``partition: -1`` on a multi-partition panel a command would act
        # on every area, so we must know the topology (via a successful poll)
        # first and refuse if it is ambiguous or still unknown.
        #
        # For a ``-1`` config the topology can genuinely change (a second
        # partition appears) between scheduled polls, and ``poll_interval`` may be
        # up to a day. A cached ``_synced`` from an earlier single-partition poll
        # would then let a command reach the cloud as ``-1`` and act on every
        # partition. So re-confirm the topology right before commanding whenever
        # it is ``-1`` (the extra round-trip only affects the -1 case and is cheap
        # for a user-initiated command); a pinned partition id is unambiguous and
        # needs a refresh only when not yet synced.
        try:
            if not self._synced or self.partition == -1:
                self._refresh(reconcile_target=False)
            if self._multi_partition_blocked:
                self.log.error(
                    "Refusing to send target state %s: the panel exposes multiple "
                    "partitions but 'partition' is -1. Pin a specific partition id "
                    "in the configuration to enable commands.",
                    value,
                )
                self._deferred_target = None
                # ``_multi_partition_blocked`` is only ever set inside
                # ``_refresh``'s no-usable-partition path, which forces
                # ``_synced = False`` on that same cycle, and it implies
                # ``partition == -1`` so the pre-command ``_refresh`` above always
                # ran. The panel state is therefore never confirmed at this point.
                # The block is permanent until the config is fixed, so no real
                # state will ever be known: show a safe default rather than leaving
                # the Home app tile stuck on the (unhonoured) request.
                self._pending_target = None
                self._set_target(HK_DISARMED)
                return
            if not self._synced:
                # The panel state/topology is not confirmed yet (e.g. still
                # unreachable). Remember the request and re-issue it automatically
                # on the first successful sync instead of dropping it. Latest wins.
                self._deferred_target = value
                # Re-assert the requested target onto the characteristic (as the
                # immediate path does below): pyhap set it on the user's write, but
                # a poll-driven ``_set_char`` closure queued just before the write
                # can run afterwards and overwrite the tile with a stale value,
                # leaving the Home app stuck on the old state while the request is
                # only remembered internally. Publish the characteristic directly
                # without touching the worker-owned ``_target_hk`` mirror, which
                # tracks the last *applied* target and must stay unchanged until the
                # deferred command is actually issued (so ``_prev_target_hk`` keeps
                # the true previous target for a TRIGGERED-aware revert). Guard the
                # publish so a newer HomeKit command queued after we dequeued this
                # one (whose own write already sits on the tile) is not clobbered by
                # this now-stale re-assertion when the loop runs the closure.
                self._set_char(
                    self.char_target,
                    value,
                    guard=lambda: not self._command_event.is_set(),
                )
                self.log.warning(
                    "Panel state not confirmed yet; deferring target %s until the "
                    "panel is reachable.",
                    value,
                )
                return
            if self._command_event.is_set():
                # A newer HomeKit command was queued while we were confirming the
                # topology; this value is already stale. Skip issuing it and let the
                # worker apply the fresher command on its next iteration. This closes
                # the common supersede window -- but a request already handed to the
                # cloud cannot be retracted, so a command that started in the tiny
                # gap before this check can still reach the panel before its
                # replacement.
                self.log.debug(
                    "Superseding target %s with a newer queued command", value
                )
                return
            # A live command supersedes any target deferred while unreachable.
            self._deferred_target = None
            self._prev_target_hk = self._target_hk
            # Re-publish the accepted target onto the characteristic (not just the
            # worker-owned mirror): pyhap already set it when the user wrote, but a
            # poll-driven ``_set_char`` closure queued just before the write can run
            # afterwards on the loop and overwrite it with a stale value. Publishing
            # here re-asserts the accepted target so the Home-app tile cannot get
            # stuck on a superseded state. Guard the publish so that if a newer
            # HomeKit command was queued after we dequeued this one -- its write
            # already sits on the tile -- this now-stale re-assertion is dropped
            # when the loop runs the closure rather than snapping the tile back off
            # the user's fresher request (the worker applies that newer command on
            # its next iteration). The worker-owned mirror is still updated so the
            # in-flight command bookkeeping stays consistent.
            self._set_target(value, guard=lambda: not self._command_event.is_set())
            self._pending_target = value
            self._pending_deadline = time.monotonic() + self._pending_grace
            try:
                token = self._issue_command(value)
            except FatalVisonicError:
                raise  # reverted and re-raised by the outer guard below
            except Exception as exc:
                self.log.error("Failed to send state %s: %s", value, exc)
                self._revert_target()
                return

            if not isinstance(token, str) or not token:
                # A commandable target must return a non-empty process token to
                # confirm against. A missing/empty/non-string token means the cloud
                # returned a malformed response (e.g. ``"process_token": null``,
                # which the library passes through as ``None`` without raising).
                # Treat it like an unconfirmed command -- surface a fault and revert
                # -- rather than silently assuming success and leaving the tile on an
                # unverified state, matching how other malformed responses are
                # handled.
                self.log.warning(
                    "Command for target %s returned no process token; treating it "
                    "as unconfirmed",
                    value,
                )
                self._set_fault(True)
                self._revert_target()
                return

            if not self._confirm_command(token):
                self.log.warning(
                    "Command for target %s was not confirmed by the panel", value
                )
                self._revert_target()
        except FatalVisonicError:
            # A fatal error anywhere in the command path -- the pre-command topology
            # refresh, issuing the command, or confirming it -- means the worker is
            # about to fault and exit, so it will not get another chance to reconcile
            # the tile. Latch the terminal-fault state and revert the target to the
            # real state (``_fail_worker`` does both atomically) before re-raising, so
            # HomeKit does not indefinitely display a command the panel definitively
            # rejected (e.g. an invalid user code) or one attempted while the cloud
            # was failing fatally, and so a write racing this exit cannot queue a
            # command the now-dead worker would never apply.
            self._fail_worker()
            raise

    def _issue_command(self, value: int) -> str | None:
        # ``value`` is guaranteed commandable by ``_apply_target``'s guard, so the
        # library's process token (or ``None`` for a malformed response) is returned
        # straight through for the caller to validate and confirm.
        if value == HK_DISARMED:
            return self.client.disarm()
        if value == HK_AWAY:
            return self.client.arm_away()
        if value == HK_STAY:
            return self.client.arm_home()
        # The only remaining commandable target is NIGHT (guarded upstream).
        return (
            self.client.arm_away()
            if self.night_arm == "away"
            else self.client.arm_home()
        )

    def _confirm_command(self, token: str, timeout: float = 30.0) -> bool:
        """Poll the Visonic process token until the command settles.

        Returns ``True`` on success (or if a newer command has been queued, so
        the caller does not revert a target that is about to be replaced) and
        ``False`` if the command failed or timed out.
        """
        deadline = time.monotonic() + timeout
        while not self._stop.is_set() and time.monotonic() < deadline:
            if self._command_event.is_set():
                # A newer target was requested; stop waiting on this one and let
                # the worker process the replacement immediately.
                self.log.debug("Confirmation superseded by a newer command")
                return True
            try:
                processes = self.client.get_process_status(token)
            except FatalVisonicError:
                raise
            except Exception as exc:
                self.log.debug("Could not read process status: %s", exc)
                if self._stop.wait(1.5):
                    return False
                continue

            # ``get_process_status`` is scoped to ``token`` (the library appends
            # it to the request URL) and each returned process carries its own
            # token, so evaluate only the process whose token matches ours: an
            # adjacent or stale process the cloud might include must never confirm
            # or fail this command. If none matches yet, keep polling until the
            # deadline rather than settling on an unrelated process.
            for process in processes:
                if process.token != token:
                    continue
                if process.error:
                    self.log.error("Panel rejected the command: %s", process.error)
                    return False
                raw_status = process.status
                if not isinstance(raw_status, str):
                    # As with the process token, the library passes ``status``
                    # through from the raw JSON without type coercion, so a
                    # malformed cloud response could deliver a non-string value.
                    # Treat it as an unconfirmed command (the caller reverts the
                    # tile) rather than raising on ``.lower()``.
                    self.log.warning(
                        "Panel returned a malformed process status (%r); treating "
                        "the command as unconfirmed",
                        raw_status,
                    )
                    return False
                status = raw_status.lower()
                if status in self.process_failure_tokens:
                    self.log.error("Command failed with status '%s'", status)
                    return False
                if status in self.process_success_tokens:
                    return True
            if self._stop.wait(1.5):
                return False
        return False

    def _revert_target(self, *, force: bool = False) -> None:
        """Restore the HomeKit target after a failed or superseded command.

        Before the first successful poll there is normally no real state to fall
        back on; the only caller that reverts in that window is the fatal-error
        guard in ``_apply_target`` (the panel definitively rejected the command or
        the cloud is failing fatally and the worker is about to exit), so we
        advertise the safe disarmed default rather than leaving the tile stuck on
        the unhonoured request. While the panel is TRIGGERED (state 4, invalid as a
        target) we fall back to the previous valid target instead of leaving the
        tile stuck on the rejected request.

        ``force=True`` reverts even when a newer command is queued. The supersede
        guard below normally defers to that queued command (the worker will apply
        it next), but a fatal error stops the worker for good, so the queued
        command would never run and the tile would stay stuck on it. The fatal
        guard therefore forces the revert onto the real state.
        """
        self._pending_target = None
        if not force and self._command_event.is_set():
            # A newer HomeKit command is already queued; it will drive the
            # target on the worker's next iteration, so reverting now would stomp
            # the value the user just set with a stale current state and leave
            # the displayed target wrong until the replacement is applied. Mirror
            # the supersede guard in ``_confirm_command``. The publish below is
            # additionally guarded on the loop, closing the window between this
            # fast-path check and the loop applying a now-stale revert.
            return
        if self._synced:
            # ``SecuritySystemTargetState`` only accepts 0-3; the panel's current
            # state can be 4 (TRIGGERED), which is invalid for the target and
            # would raise inside pyhap. Fall back to the previous valid target in
            # that case so the Home app tile does not stay on the failed request.
            revert = (
                self._current_hk
                if self._current_hk != HK_TRIGGERED
                else self._prev_target_hk
            )
            self._set_target(
                revert,
                guard=None if force else lambda: not self._command_event.is_set(),
            )
        else:
            # No confirmed panel state to fall back on (a fatal error during the
            # pre-command topology refresh, before any successful poll). Show the
            # safe disarmed default -- the same value advertised before the first
            # poll -- rather than leaving the Home-app tile stuck on the request.
            self._set_target(
                HK_DISARMED,
                guard=None if force else lambda: not self._command_event.is_set(),
            )


@register_platform("visonic_alarm")
class VisonicAlarmPlatform(Platform):
    """Platform that creates the Visonic alarm accessory."""

    def __init__(
        self,
        driver: AccessoryDriver,
        config: dict[str, Any],
        logger: logging.Logger,
    ) -> None:
        super().__init__(driver, config, logger)
        self._accessory: VisonicAlarmAccessory | None = None

    def _validated_config(self) -> dict[str, Any]:
        cfg = self.config
        required = [
            "hostname",
            "app_id",
            "panel_serial",
            "user_email",
            "user_password",
            "user_code",
        ]
        allowed = set(required) | {
            "platform",
            "name",
            "night_arm",
            "partition",
            "poll_interval",
            "triggered_states",
            "process_success_states",
            "process_failure_states",
            "rest_version",
        }
        unknown = sorted(set(cfg) - allowed)
        if unknown:
            raise ConfigError(
                "Unknown parameters in the 'visonic_alarm' platform: "
                + ", ".join(unknown)
            )

        missing = [key for key in required if cfg.get(key) is None]
        if missing:
            raise ConfigError(
                "Missing parameters in the 'visonic_alarm' platform: "
                + ", ".join(missing)
            )

        # Credentials must be quoted strings. YAML silently parses an unquoted
        # ``user_code: 0000`` as the integer 0 (dropping the leading zeros), so we
        # reject non-string credentials with a hint to quote them instead of
        # sending a mangled value to the panel.
        for key in required:
            value = cfg[key]
            if not isinstance(value, str):
                # Never echo the received value: it is a credential, and the
                # ConfigError is logged to the service/container journal. Report
                # only the key, a constant quoting example and the received type.
                raise ConfigError(
                    f"visonic_alarm.{key} must be a quoted string "
                    f'(e.g. {key}: "your-value"); got {type(value).__name__}'
                )
            if not value.strip():
                raise ConfigError(f"visonic_alarm.{key} must not be empty")

        # The library builds ``https://<hostname>/rest_api/...``; a scheme, path,
        # userinfo, query/fragment or whitespace in the hostname would corrupt or
        # redirect that URL, so require a bare host (optionally ``host:port``).
        # A backslash is rejected too: Requests/urllib treat ``host\seg`` as a
        # path separator (``https://host/%5Cseg/...``), injecting a path segment.
        # Square brackets are rejected as well: they are the URL delimiters for an
        # IPv6 literal, and Requests raises ``InvalidURL`` (a transient-looking
        # ``RequestException`` the reconnect loop would otherwise retry forever)
        # when they appear in a host it cannot parse. A percent sign is rejected
        # for the same reason: Requests treats it as the start of a percent-encoded
        # octet and raises ``InvalidURL`` on a host it cannot parse.
        hostname = cfg["hostname"].strip()
        if (
            not hostname
            or "://" in hostname
            or "/" in hostname
            or "\\" in hostname
            or any(c.isspace() for c in hostname)
            or any(c in hostname for c in "@?#[]%")
        ):
            # If userinfo (``user:secret@host``) is present, echoing the raw value
            # would leak the embedded credential into the service journal, so
            # redact everything up to and including the ``@`` before reporting.
            raw = cfg["hostname"]
            shown = "***@" + raw.rsplit("@", 1)[1] if "@" in raw else raw
            raise ConfigError(
                "visonic_alarm.hostname must be a bare host name without a "
                "scheme, path, credentials or query (e.g. "
                f"'visonic.tycomonitor.com'); got {shown!r}"
            )
        if hostname.count(":") > 1:
            # More than one colon means an IPv6 literal (e.g. ``::1``). The
            # upstream library builds ``https://<hostname>/...`` without
            # bracketing, so an IPv6 literal is unsupported by design and would
            # otherwise be mis-parsed below as ``host=':'`` / ``port='1'``.
            raise ConfigError(
                "visonic_alarm.hostname must be a bare host name (optionally "
                "'host:port'); IPv6 literals are not supported by the upstream "
                f"library. Got {cfg['hostname']!r}"
            )
        if hostname.startswith("*"):
            # A leading ``*`` is how a TLS wildcard certificate subject is written,
            # not a connectable host. Requests rejects ``host.startswith(('*', '.'))``
            # in ``prepare_url`` with ``InvalidURL`` -- a transient-looking
            # ``RequestException`` the reconnect loop would otherwise retry forever --
            # so reject it up front, like the bracket/percent cases above. A leading
            # dot is already caught by the empty-label check below; a ``*`` in any
            # other position merely fails DNS like an ordinary typo and is left to
            # the normal transient-retry path (see the hyphen-placement rationale).
            raise ConfigError(
                "visonic_alarm.hostname must be a bare host name, not a wildcard "
                "pattern; a leading '*' is not a connectable host. Got "
                f"{cfg['hostname']!r}"
            )
        if ":" in hostname:
            host_part, _, port_part = hostname.rpartition(":")
            if (
                not host_part
                or not port_part.isascii()
                or not port_part.isdigit()
                or not 1 <= int(port_part) <= 65535
            ):
                raise ConfigError(
                    "visonic_alarm.hostname port must be a number in 1-65535 "
                    f"(got {hostname!r})"
                )
            port_suffix = ":" + port_part
        else:
            host_part = hostname
            port_suffix = ""

        # Reject structurally invalid DNS names that can never resolve, so an
        # obvious typo (``example..com``, a leading dot, or a bare ``.``) fails
        # fast here as a permanent ConfigError instead of leaving the reconnect
        # loop retrying a name that will never succeed. A single trailing dot is
        # the valid fully-qualified-domain root and is allowed; any *other* empty
        # label is not.
        labels_source = host_part[:-1] if host_part.endswith(".") else host_part
        if not labels_source or any(not label for label in labels_source.split(".")):
            raise ConfigError(
                "visonic_alarm.hostname is not a valid host name: it contains an "
                "empty DNS label (a leading dot, consecutive dots or a bare '.'). "
                f"Got {cfg['hostname']!r}"
            )

        # Canonicalise the host to the exact ASCII form the HTTP client will use, so
        # a structurally invalid or non-connectable name fails fast here (permanent
        # ConfigError) instead of leaving the reconnect loop retrying forever, and so
        # the value we hand back is byte-for-byte what actually goes on the wire.
        #
        # Two encoders are in play and they must be matched to how each name reaches
        # the network:
        #   * Pure-ASCII names are passed through untouched. urllib3 IDNA-encodes each
        #     label with the stdlib codec (``host.encode('idna')`` in
        #     ``urllib3.util.connection.create_connection``) at connect time, which
        #     only validates label lengths for ASCII input; we mirror that here to
        #     reject a label over the 63-octet DNS limit (otherwise urllib3 raises a
        #     ``LocationParseError`` that Requests resurfaces as a transient-looking
        #     ``InvalidURL`` the loop would retry forever). ASCII is preserved exactly,
        #     including case and a trailing FQDN root.
        #   * Non-ASCII names are IDNA-encoded by *Requests itself* before urllib3 sees
        #     them, using the modern ``idna`` package with UTS-46 processing
        #     (``idna.encode(host, uts46=True)`` in ``PreparedRequest.prepare_url``),
        #     not the stdlib IDNA-2003 codec. Those two disagree on real names -- e.g.
        #     stdlib maps ``faß.de`` to ``fass.de`` while Requests resolves
        #     ``xn--fa-hia.de`` -- so canonicalising a non-ASCII host with the stdlib
        #     codec would silently point the plugin (and its credentials) at a
        #     different domain than the one the request actually reaches. We therefore
        #     canonicalise non-ASCII hosts with the same ``idna`` package and UTS-46
        #     option, rejecting anything it deems invalid (Requests would raise
        #     ``InvalidURL`` for the same input, i.e. a permanently unusable host).
        # The trailing-dot root was already stripped, so a valid FQDN root is
        # unaffected.
        if labels_source.isascii():
            try:
                encoded_host = labels_source.encode("idna")
            except UnicodeError:
                raise ConfigError(
                    "visonic_alarm.hostname is not a valid host name: a DNS label "
                    f"is longer than the 63-octet limit. Got {cfg['hostname']!r}"
                ) from None
            canonical_labels = labels_source
        else:
            try:
                encoded_host = idna.encode(labels_source, uts46=True)
            except idna.IDNAError as exc:
                raise ConfigError(
                    "visonic_alarm.hostname is not a valid international host name: "
                    f"it cannot be IDNA-encoded. Got {cfg['hostname']!r}"
                ) from exc
            canonical_labels = encoded_host.decode("ascii")
        if len(encoded_host) > 253:
            # A DNS name is at most 255 octets on the wire (253 in presentation
            # form); a longer name can never be encoded in a query, so it fails
            # resolution with a transient-looking ``gaierror`` the reconnect loop
            # would retry forever. Reject it up front as a permanent ConfigError,
            # like the empty/overlong-label cases above.
            raise ConfigError(
                "visonic_alarm.hostname is not a valid host name: it exceeds the "
                f"253-octet DNS name limit. Got {cfg['hostname']!r}"
            )
        canonical_hostname = canonical_labels
        if host_part.endswith("."):
            canonical_hostname += "."  # restore the stripped FQDN root
        canonical_hostname += port_suffix

        try:
            app_uuid = uuid.UUID(str(cfg["app_id"]))
        except (ValueError, AttributeError, TypeError) as exc:
            raise ConfigError(
                f"visonic_alarm.app_id must be a valid UUID (got {cfg['app_id']!r})"
            ) from exc
        if app_uuid.int == 0:
            raise ConfigError(
                "visonic_alarm.app_id must be a unique per-installation UUID, "
                "not the nil/placeholder UUID. Generate one with "
                "'python -c \"import uuid; print(uuid.uuid4())\"'."
            )

        night_arm = str(cfg.get("night_arm", "home")).lower()
        if night_arm not in {"home", "away"}:
            raise ConfigError(
                f"visonic_alarm.night_arm must be 'home' or 'away' "
                f"(got {night_arm!r})"
            )

        raw_partition = cfg.get("partition", -1)
        if isinstance(raw_partition, (bool, float)):
            raise ConfigError(
                f"visonic_alarm.partition must be an integer (got {raw_partition!r})"
            )
        try:
            partition = int(raw_partition)
        except (ValueError, TypeError) as exc:
            raise ConfigError(
                f"visonic_alarm.partition must be an integer "
                f"(got {cfg.get('partition')!r})"
            ) from exc
        if partition < -1:
            raise ConfigError(
                "visonic_alarm.partition must be -1 (single-partition system) or "
                f"a non-negative partition id (got {partition})"
            )

        raw_poll = cfg.get("poll_interval", 15)
        if isinstance(raw_poll, (bool, float)):
            raise ConfigError(
                f"visonic_alarm.poll_interval must be an integer (got {raw_poll!r})"
            )
        try:
            poll_interval = int(raw_poll)
        except (ValueError, TypeError) as exc:
            raise ConfigError(
                f"visonic_alarm.poll_interval must be an integer "
                f"(got {cfg.get('poll_interval')!r})"
            ) from exc
        if poll_interval < 5:
            raise ConfigError("visonic_alarm.poll_interval must be at least 5 seconds")
        if poll_interval > _MAX_POLL_INTERVAL:
            # ``threading.Event.wait`` converts the timeout to a C ``time_t`` and
            # raises ``OverflowError`` for absurdly large values, which would trip
            # the worker into an endless reconnect loop. Cap it at a day; nobody
            # legitimately polls an alarm less often than that.
            raise ConfigError(
                "visonic_alarm.poll_interval must be at most "
                f"{_MAX_POLL_INTERVAL} seconds (once per day)"
            )

        triggered = cfg.get("triggered_states")
        if triggered is None:
            triggered_tokens = set(_DEFAULT_TRIGGERED_TOKENS)
        else:
            if not isinstance(triggered, list) or not all(
                isinstance(item, str) for item in triggered
            ):
                raise ConfigError(
                    "visonic_alarm.triggered_states must be a list of strings"
                )
            triggered_tokens = {
                item.strip().upper() for item in triggered if item.strip()
            }
            if not triggered_tokens:
                # An empty (or whitespace-only) list would silently disable alarm
                # detection, so reject it as a dangerous misconfiguration.
                raise ConfigError(
                    "visonic_alarm.triggered_states must not be empty; omit it "
                    "to use the defaults"
                )

        process_success = self._process_tokens(
            cfg.get("process_success_states"),
            "process_success_states",
            _PROCESS_SUCCESS,
        )
        process_failure = self._process_tokens(
            cfg.get("process_failure_states"),
            "process_failure_states",
            _PROCESS_FAILURE,
        )
        overlap = process_success & process_failure
        if overlap:
            raise ConfigError(
                "visonic_alarm.process_success_states and "
                "process_failure_states must not share tokens; a shared token "
                f"would always be read as failure. Conflicting: {sorted(overlap)}"
            )
        rest_version = cfg.get("rest_version")
        if rest_version is not None and (
            not isinstance(rest_version, str) or not rest_version.strip()
        ):
            raise ConfigError(
                "visonic_alarm.rest_version must be a non-empty string "
                f"(e.g. '10.0'); got {rest_version!r}"
            )

        name = cfg.get("name", "Alarm")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError("visonic_alarm.name must be a non-empty string")

        return {
            "hostname": canonical_hostname,
            "app_id": str(app_uuid),
            # panel_serial and user_email are identifiers that never legitimately
            # carry surrounding whitespace, so trim them: a stray space/newline
            # slipping in via an env file would otherwise be sent verbatim to the
            # cloud and surface as a confusing auth rejection. user_password and
            # user_code are left exactly as given -- a secret may intentionally
            # contain leading/trailing whitespace and must not be silently altered.
            "panel_serial": cfg["panel_serial"].strip(),
            "user_email": cfg["user_email"].strip(),
            "user_password": cfg["user_password"],
            "user_code": cfg["user_code"],
            "rest_version": rest_version.strip() if rest_version is not None else None,
            "name": name,
            "night_arm": night_arm,
            "partition": partition,
            "poll_interval": poll_interval,
            "triggered_tokens": triggered_tokens,
            "process_success_tokens": process_success,
            "process_failure_tokens": process_failure,
        }

    @staticmethod
    def _process_tokens(
        value: Any, key: str, default: frozenset[str] | set[str]
    ) -> set[str]:
        if value is None:
            return set(default)
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            raise ConfigError(f"visonic_alarm.{key} must be a list of strings")
        tokens = {item.strip().lower() for item in value if item.strip()}
        if not tokens:
            raise ConfigError(f"visonic_alarm.{key} must not be empty")
        return tokens

    def accessories(self) -> list[Accessory]:
        validated = self._validated_config()

        from .. import __version__

        client = VisonicClient(
            hostname=validated["hostname"],
            app_id=validated["app_id"],
            panel_serial=validated["panel_serial"],
            user_email=validated["user_email"],
            user_password=validated["user_password"],
            user_code=validated["user_code"],
            partition=validated["partition"],
            rest_version=validated["rest_version"],
            logger=self.log,
        )

        accessory = VisonicAlarmAccessory(
            driver=self.driver,
            name=validated["name"],
            client=client,
            poll_interval=validated["poll_interval"],
            night_arm=validated["night_arm"],
            partition=validated["partition"],
            triggered_tokens=validated["triggered_tokens"],
            logger=self.log,
            serial=str(validated["panel_serial"]),
            firmware=__version__,
            process_success_tokens=validated["process_success_tokens"],
            process_failure_tokens=validated["process_failure_tokens"],
        )
        self._accessory = accessory
        return [accessory]

    def teardown(self) -> None:
        if self._accessory is not None:
            self._accessory.request_stop()
