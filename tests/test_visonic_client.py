from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from hbridge.plugins import visonic_alarm as va
from hbridge.plugins.visonic_alarm import FatalVisonicError, VisonicClient
from visonic import exceptions as vex


class FakeSetup:
    """Programmable fake of ``visonic.alarm.Setup``.

    ``effects`` is a shared list consumed on each ``get_status`` call; an entry
    that is an Exception (class or instance) is raised, anything else returned.
    """

    def __init__(self, effects=None, api_version="latest"):
        self._effects = effects if effects is not None else []
        self.api_version = api_version
        self.authed = False
        self.logged = False

    def set_rest_version(self, version):
        pass

    def authenticate(self, email, password):
        self.authed = True
        return True

    def panel_login(self, serial, code):
        self.logged = True
        return True

    def get_status(self):
        effect = self._effects.pop(0)
        if isinstance(effect, type) and issubclass(effect, BaseException):
            raise effect()
        if isinstance(effect, BaseException):
            raise effect
        return effect


def _client(monkeypatch, effects, sleep=True):
    created = []

    def factory(hostname, app_id, api_version="latest"):
        setup = FakeSetup(effects, api_version=api_version)
        created.append(setup)
        return setup

    monkeypatch.setattr(va.visonic_alarm, "Setup", factory)
    if sleep:
        monkeypatch.setattr(va.time, "sleep", lambda *_: None)
    client = VisonicClient(
        "host", "app", "serial", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    return client, created


def test_success(monkeypatch):
    client, created = _client(monkeypatch, ["STATUS_OBJ"])
    assert client.get_status() == "STATUS_OBJ"
    assert created[0].authed and created[0].logged


def test_reauth_on_session_error(monkeypatch):
    # First call raises a session error, then a fresh session succeeds.
    client, created = _client(monkeypatch, [vex.SessionTokenError, "OK"])
    assert client.get_status() == "OK"
    # Two Setup instances: original + reconnected.
    assert len(created) == 2


def test_session_error_backs_off_before_reauth(monkeypatch):
    # A session error must back off briefly before re-authenticating so a flapping
    # session cannot fire three rapid logins and itself trip the cloud throttle.
    delays: list[float] = []
    monkeypatch.setattr(va.time, "sleep", lambda d: delays.append(d))
    client, _ = _client(
        monkeypatch,
        [vex.SessionTokenError, vex.SessionTokenError, "OK"],
        sleep=False,
    )
    assert client.get_status() == "OK"
    assert delays == [2, 4]  # min(2**attempt, 8) between attempts 1->2 and 2->3


def test_fatal_error_raises_fatal(monkeypatch):
    client, _ = _client(monkeypatch, [vex.WrongUsernameOrPasswordError])
    with pytest.raises(FatalVisonicError):
        client.get_status()


def test_transient_retries_then_succeeds(monkeypatch):
    client, _created = _client(
        monkeypatch, [vex.ConnectionTimeoutError, vex.PanelNotConnectedError, "OK"]
    )
    assert client.get_status() == "OK"


def test_transient_exhausts_and_raises(monkeypatch):
    client, _ = _client(
        monkeypatch,
        [
            vex.ConnectionTimeoutError,
            vex.ConnectionTimeoutError,
            vex.ConnectionTimeoutError,
        ],
    )
    with pytest.raises(vex.ConnectionTimeoutError):
        client.get_status()


def test_login_block_waits_reported_delay(monkeypatch):
    # A temporary login block is retried, waiting the duration reported in the
    # exception message rather than the short generic transient backoff.
    delays: list[float] = []
    monkeypatch.setattr(va.time, "sleep", lambda d: delays.append(d))
    client, _ = _client(
        monkeypatch,
        [vex.LoginTemporaryBlockedError("Blocked, 44 seconds remaining"), "OK"],
        sleep=False,
    )
    assert client.get_status() == "OK"
    assert delays == [44]


def test_login_throttle_final_attempt_waits_cooldown(monkeypatch):
    # Even the final (3rd) throttled attempt must wait out the cooldown before
    # giving up and re-raising. A throttle can surface to a caller that swallows
    # it and merely reschedules the next poll (``_refresh`` -> ``poll_interval``);
    # skipping the wait on the last attempt would let that next login fire while
    # still blocked and extend the throttle -- the very thing the cooldown avoids.
    delays: list[float] = []
    monkeypatch.setattr(va.time, "sleep", lambda d: delays.append(d))
    client, _ = _client(
        monkeypatch,
        [
            vex.LoginTemporaryBlockedError("Blocked, 44 seconds remaining"),
            vex.LoginTemporaryBlockedError("Blocked, 44 seconds remaining"),
            vex.LoginTemporaryBlockedError("Blocked, 44 seconds remaining"),
        ],
        sleep=False,
    )
    with pytest.raises(vex.LoginTemporaryBlockedError):
        client.get_status()
    # Cooldown honoured on all three attempts, not just the first two.
    assert delays == [44, 44, 44]


def test_parse_login_block_delay():
    assert va._parse_login_block_delay("Blocked, 44 seconds remaining") == 44
    # No parseable duration -> default.
    assert va._parse_login_block_delay("temporarily blocked") == (
        va._LOGIN_BLOCK_DEFAULT_DELAY
    )
    # Absurd value is clamped to the maximum.
    assert va._parse_login_block_delay("9999999 seconds") == va._LOGIN_BLOCK_MAX_DELAY


def test_parse_login_block_delay_honours_full_window():
    # A realistic multi-minute window must be honoured in full, not capped below
    # itself (otherwise the worker would re-attempt while still blocked).
    assert va._parse_login_block_delay("300 seconds remaining") == 300
    assert va._LOGIN_BLOCK_MAX_DELAY >= 300


def test_fatal_error_resets_session(monkeypatch):
    # A fatal operational error must drop the session (reset) before surfacing,
    # so its pooled sockets are not retained after the worker stops.
    client, _ = _client(monkeypatch, [vex.WrongUsernameOrPasswordError])
    with pytest.raises(FatalVisonicError):
        client.get_status()
    assert client._alarm is None


def test_none_response_typeerror_is_retried(monkeypatch):
    # A None response body inside the library surfaces as TypeError (e.g.
    # ``None['process_token']``); the client must reset/retry it instead of
    # letting it escape the error classification.
    client, created = _client(
        monkeypatch,
        [TypeError("'NoneType' object is not subscriptable"), "OK"],
    )
    assert client.get_status() == "OK"
    assert len(created) == 2


def test_json_decode_error_is_retried(monkeypatch):
    # A non-JSON 4xx error body makes the library raise json.JSONDecodeError (a
    # ValueError) from json.loads; the client must reset/retry it as transient
    # instead of letting it escape the classification into a full worker reconnect.
    client, created = _client(
        monkeypatch,
        [json.JSONDecodeError("Expecting value", "", 0), "OK"],
    )
    assert client.get_status() == "OK"
    assert len(created) == 2


def test_login_attempts_limit_waits_cooldown(monkeypatch):
    # HTTP 442 (attempts limit) is a temporary throttle, not a permanent
    # misconfiguration: it must be waited out (long cooldown) and recovered from,
    # never surfaced as FatalVisonicError.
    delays: list[float] = []
    monkeypatch.setattr(va.time, "sleep", lambda d: delays.append(d))
    client, _ = _client(
        monkeypatch,
        [vex.LoginAttemptsLimitReachedError("Login attempts limit reached."), "OK"],
        sleep=False,
    )
    assert client.get_status() == "OK"
    assert delays == [va._LOGIN_LIMIT_COOLDOWN]


def test_unclassified_error_is_surfaced_immediately(monkeypatch):
    # A generic visonic ``Error`` the client does not specifically classify (e.g.
    # an HTTP 404 -> ``NotFoundError``) is surfaced at once -- reset + re-raise on
    # the first attempt -- rather than retried inside ``_call``; the worker's own
    # reconnect loop handles it one layer up. This locks in the deliberate
    # "surface unknown errors rather than hide them" contract of the catch-all.
    effects = [vex.NotFoundError, "OK"]
    client, created = _client(monkeypatch, effects)
    with pytest.raises(vex.NotFoundError):
        client.get_status()
    assert len(created) == 1  # single attempt, no in-``_call`` retry
    assert effects == ["OK"]  # the retry slot was never consumed


def test_setup_not_found_is_fatal(monkeypatch):
    # A 404 during *setup* (a reachable host that does not serve the REST API at
    # the expected path -- typically a wrong hostname) surfaces as NotFoundError
    # from Setup construction. Unlike a 404 during a later API call, it can never
    # succeed by retrying, so connect() must raise FatalVisonicError (stopping the
    # worker with an actionable message) instead of leaving the reconnect loop
    # hammering a dead endpoint forever.
    def factory(hostname, app_id, api_version="latest"):
        raise vex.NotFoundError()

    monkeypatch.setattr(va.visonic_alarm, "Setup", factory)
    monkeypatch.setattr(va.time, "sleep", lambda *_: None)
    client = VisonicClient(
        "host", "app", "serial", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(FatalVisonicError):
        client.connect()


def test_missing_key_and_index_are_retried(monkeypatch):
    # A 200 response missing an expected key/index makes the library raise
    # KeyError (e.g. ``res['user_token']``/``status['partitions']``) or IndexError
    # (e.g. ``api['extras'][0]``). Both mean the cloud returned a malformed body,
    # so the client must reset/retry them as transient rather than let them escape
    # into a HomeKit command revert or an unclassified worker reconnect.
    client, created = _client(monkeypatch, [KeyError("process_token"), "OK"])
    assert client.get_status() == "OK"
    assert len(created) == 2
    client, created = _client(
        monkeypatch, [IndexError("list index out of range"), "OK"]
    )
    assert client.get_status() == "OK"
    assert len(created) == 2


def test_login_throttle_delay_uses_reported_window():
    # A temporary block that reports a window uses it; an attempts-limit block
    # (which reports none) falls back to the long cooldown.
    reported = vex.LoginTemporaryBlockedError("blocked (44 seconds remaining)")
    assert va._login_throttle_delay(reported) == 44
    windowless = vex.LoginAttemptsLimitReachedError("Login attempts limit reached.")
    assert va._login_throttle_delay(windowless) == va._LOGIN_LIMIT_COOLDOWN


def test_login_throttle_delay_keys_off_type_not_message():
    # A temporary block whose message omits the window must fall back to the
    # short block default -- not the long attempts-limit cooldown -- because the
    # classification is by exception type, not by parsing the message text.
    windowless_block = vex.LoginTemporaryBlockedError("Login is temporary blocked.")
    assert va._login_throttle_delay(windowless_block) == va._LOGIN_BLOCK_DEFAULT_DELAY


def test_setup_not_allowed_is_fatal(monkeypatch):
    # HTTP 403 error 10010 ("NotAllowed") during authentication/panel login is a
    # permanent authorization denial: retrying re-sends the same rejected
    # credentials, only hammering the cloud and risking a login-throttle/lockout.
    # connect() must surface it as FatalVisonicError (stopping the worker) and
    # still close the half-open session, mirroring the NotFoundError handling.
    closed = []

    class FakeSession:
        def close(self):
            closed.append(True)

    class NotAllowedSetup:
        def __init__(self, *_a, **_k):
            self.api = SimpleNamespace(_API__session=FakeSession())

        def authenticate(self, *_a):
            raise vex.NotAllowedError()

        def panel_login(self, *_a):  # pragma: no cover - never reached
            return True

    monkeypatch.setattr(va.visonic_alarm, "Setup", lambda *a, **k: NotAllowedSetup())
    client = VisonicClient(
        "host", "app", "serial", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(FatalVisonicError):
        client.connect()
    assert closed == [True]


def test_failed_connect_closes_session(monkeypatch):
    # A connection that fails during authentication must still close the
    # library's requests.Session instead of leaking it until GC.
    closed = []

    class FakeSession:
        def close(self):
            closed.append(True)

    class LeakySetup:
        def __init__(self, *_a, **_k):
            self.api = SimpleNamespace(_API__session=FakeSession())

        def authenticate(self, *_a):
            raise vex.WrongUsernameOrPasswordError("nope")

        def panel_login(self, *_a):  # pragma: no cover - never reached
            return True

    monkeypatch.setattr(va.visonic_alarm, "Setup", lambda *a, **k: LeakySetup())
    client = VisonicClient(
        "host", "app", "serial", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(FatalVisonicError):
        client.connect()
    assert closed == [True]


def test_setup_construction_failure_closes_session(monkeypatch):
    # ``Setup.__init__`` creates the requests.Session and *then* performs a
    # network round-trip (REST-version discovery). If that round-trip raises,
    # connect() must still close the session created moments earlier instead of
    # leaking it. connect() builds the real class via __new__ so the
    # partially-initialised instance stays reachable for cleanup.
    closed = []

    class FakeSession:
        def close(self):
            closed.append(True)

    class LeakyOnInit:
        def __init__(self, *_a, **_k):
            # Mirror the library: session exists before the failing round-trip.
            self.api = SimpleNamespace(_API__session=FakeSession())
            raise vex.ConnectionTimeoutError()

    monkeypatch.setattr(va.visonic_alarm, "Setup", LeakyOnInit)
    client = VisonicClient(
        "host", "app", "serial", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(vex.ConnectionTimeoutError):
        client.connect()
    assert client._alarm is None
    assert closed == [True]


def test_setup_non_json_body_is_transient_not_fatal(monkeypatch):
    # visonicalarm decodes even error bodies as JSON before mapping the HTTP
    # status, so a non-JSON response (a wrong host's HTML 404, or a transient
    # HTML 5xx from a cloud CDN/load balancer) surfaces from Setup as a
    # json.JSONDecodeError with the status irrecoverable. Because it cannot be
    # told apart from a transient cloud-edge outage, connect() must keep it in the
    # transient class (re-raise for the reconnect loop to retry) rather than
    # converting it to FatalVisonicError, while still closing the half-open
    # session.
    closed = []

    class FakeSession:
        def close(self):
            closed.append(True)

    class NonJsonSetup:
        def __init__(self, *_a, **_k):
            self.api = SimpleNamespace(_API__session=FakeSession())
            raise json.JSONDecodeError("Expecting value", "<html>404</html>", 0)

    monkeypatch.setattr(va.visonic_alarm, "Setup", NonJsonSetup)
    client = VisonicClient(
        "host", "app", "serial", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(json.JSONDecodeError):
        client.connect()
    assert client._alarm is None
    assert closed == [True]


def test_authenticate_rejection_is_fatal(monkeypatch):
    # authenticate() returns False (without raising) when the server rejects the
    # credentials; connect() must treat that as fatal and not publish a session.
    def factory(hostname, app_id, api_version="latest"):
        setup = FakeSetup([])
        setup.authenticate = lambda email, password: False
        return setup

    monkeypatch.setattr(va.visonic_alarm, "Setup", factory)
    client = VisonicClient(
        "h", "a", "s", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(FatalVisonicError):
        client.connect()
    assert client._alarm is None


def test_panel_login_rejection_is_fatal(monkeypatch):
    # panel_login() returns False when the panel serial / user code is rejected.
    def factory(hostname, app_id, api_version="latest"):
        setup = FakeSetup([])
        setup.panel_login = lambda serial, code: False
        return setup

    monkeypatch.setattr(va.visonic_alarm, "Setup", factory)
    client = VisonicClient(
        "h", "a", "s", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(FatalVisonicError):
        client.connect()
    assert client._alarm is None


def test_connect_assigns_only_after_success(monkeypatch):
    def factory(hostname, app_id, api_version="latest"):
        setup = FakeSetup([])

        def boom(*a):
            raise vex.ConnectionTimeoutError()

        setup.panel_login = boom
        return setup

    monkeypatch.setattr(va.visonic_alarm, "Setup", factory)
    client = VisonicClient(
        "h", "a", "s", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    with pytest.raises(vex.ConnectionTimeoutError):
        client.connect()
    assert client._alarm is None


def test_unsupported_rest_version_is_fatal(monkeypatch):
    # A bad rest_version can never succeed by retrying, so connect() must raise
    # a FatalVisonicError to stop the worker instead of looping forever. The real
    # Setup constructor performs the version selection, so the failure surfaces
    # from construction itself.
    def factory(hostname, app_id, api_version="latest"):
        if api_version != "latest":
            raise vex.UnsupportedRestAPIVersionError()
        return FakeSetup([])

    monkeypatch.setattr(va.visonic_alarm, "Setup", factory)
    client = VisonicClient(
        "h", "a", "s", "e", "p", "c", -1, "99.0", logging.getLogger("t")
    )
    with pytest.raises(FatalVisonicError):
        client.connect()
    assert client._alarm is None


def test_reset_closes_underlying_session(monkeypatch):
    class FakeSession:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    session = FakeSession()

    def factory(hostname, app_id, api_version="latest"):
        setup = FakeSetup(["OK"])
        setup.api = SimpleNamespace(_API__session=session)
        return setup

    monkeypatch.setattr(va.visonic_alarm, "Setup", factory)
    client = VisonicClient(
        "h", "a", "s", "e", "p", "c", -1, None, logging.getLogger("t")
    )
    client.connect()
    client.reset()
    assert session.closed is True
    assert client._alarm is None


def test_commands_return_token(monkeypatch):
    _client(monkeypatch, [])
    # Replace get_status effects with dedicated command stubs.
    setup = FakeSetup([])
    monkeypatch.setattr(
        va.visonic_alarm, "Setup", lambda h, a, api_version="latest": setup
    )
    setup.arm_home = lambda p: "tok-home"
    setup.arm_away = lambda p: "tok-away"
    setup.disarm = lambda p: "tok-disarm"
    client2 = VisonicClient(
        "h", "a", "s", "e", "p", "c", 2, None, logging.getLogger("t")
    )
    assert client2.arm_home() == "tok-home"
    assert client2.arm_away() == "tok-away"
    assert client2.disarm() == "tok-disarm"
