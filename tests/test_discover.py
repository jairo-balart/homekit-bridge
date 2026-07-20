from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# ``tools/discover.py`` is a standalone one-shot CLI (not part of the installed
# package), so load it directly by path for testing.
_DISCOVER_PATH = Path(__file__).resolve().parent.parent / "tools" / "discover.py"
_spec = importlib.util.spec_from_file_location("discover", _DISCOVER_PATH)
assert _spec and _spec.loader
discover = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(discover)


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    for name in (
        "VISONIC_EMAIL",
        "VISONIC_PASSWORD",
        "VISONIC_PANEL_SERIAL",
        "VISONIC_USER_CODE",
        "VISONIC_APP_ID",
        "VISONIC_HOSTNAME",
    ):
        monkeypatch.delenv(name, raising=False)


def test_from_env_prefers_cli_value(monkeypatch):
    monkeypatch.setenv("VISONIC_EMAIL", "env@example.com")
    assert discover._from_env("cli@example.com", "VISONIC_EMAIL") == "cli@example.com"


def test_from_env_falls_back_to_environment(monkeypatch):
    monkeypatch.setenv("VISONIC_EMAIL", "env@example.com")
    assert discover._from_env(None, "VISONIC_EMAIL") == "env@example.com"


def test_from_env_returns_none_when_unset():
    assert discover._from_env(None, "VISONIC_EMAIL") is None


def test_resolve_secret_returns_cli_value():
    assert (
        discover._resolve_secret("pw", "VISONIC_PASSWORD", "pw", required=True) == "pw"
    )


def test_resolve_secret_uses_environment(monkeypatch):
    monkeypatch.setenv("VISONIC_PASSWORD", "envpw")
    assert (
        discover._resolve_secret(None, "VISONIC_PASSWORD", "pw", required=True)
        == "envpw"
    )


def test_resolve_secret_prompts_when_required(monkeypatch):
    monkeypatch.setattr(discover.getpass, "getpass", lambda _p: "prompted")
    assert (
        discover._resolve_secret(None, "VISONIC_PASSWORD", "pw", required=True)
        == "prompted"
    )


def test_resolve_secret_optional_returns_none_without_prompt(monkeypatch):
    def _boom(_p):
        raise AssertionError("must not prompt when not required")

    monkeypatch.setattr(discover.getpass, "getpass", _boom)
    assert (
        discover._resolve_secret(None, "VISONIC_USER_CODE", "code", required=False)
        is None
    )


def test_resolve_secret_treats_blank_cli_as_missing(monkeypatch):
    # A blank/whitespace-only CLI secret is not a real value; it must fall through
    # to the prompt (required) rather than being sent to the library, which would
    # reject it as a required-field error.
    monkeypatch.setattr(discover.getpass, "getpass", lambda _p: "prompted")
    assert (
        discover._resolve_secret("   ", "VISONIC_PASSWORD", "pw", required=True)
        == "prompted"
    )


def test_resolve_secret_treats_blank_env_as_missing(monkeypatch):
    monkeypatch.setenv("VISONIC_PASSWORD", "  ")
    monkeypatch.setattr(discover.getpass, "getpass", lambda _p: "prompted")
    assert (
        discover._resolve_secret(None, "VISONIC_PASSWORD", "pw", required=True)
        == "prompted"
    )


def test_resolve_secret_blank_optional_returns_none(monkeypatch):
    # A blank optional user code must be treated as absent (return None) rather
    # than an empty string, which would later silently skip the panel-detail step.
    def _boom(_p):
        raise AssertionError("must not prompt when not required")

    monkeypatch.setattr(discover.getpass, "getpass", _boom)
    assert (
        discover._resolve_secret("  ", "VISONIC_USER_CODE", "code", required=False)
        is None
    )


def test_main_rejects_whitespace_email(monkeypatch):
    monkeypatch.setenv("VISONIC_EMAIL", "   ")
    with pytest.raises(SystemExit) as excinfo:
        discover.main(["--password", "secret"])
    assert excinfo.value.code == 2


def test_main_blank_panel_serial_does_not_force_user_code_prompt(monkeypatch):
    # A whitespace-only panel serial must be treated as absent so it does not make
    # the (otherwise optional) user code required and trigger an interactive prompt.
    monkeypatch.setenv("VISONIC_PANEL_SERIAL", "   ")

    prompted: list[str] = []

    def _record_prompt(prompt):
        prompted.append(prompt)
        return "x"

    monkeypatch.setattr(discover.getpass, "getpass", _record_prompt)

    def _fake_setup(hostname, app_id, api_version="latest"):
        raise RuntimeError("stop")  # short-circuit main() right after construction

    monkeypatch.setattr(discover.visonic_alarm, "Setup", _fake_setup)
    discover.main(["--email", "a@b.c", "--password", "secret"])
    assert prompted == []  # blank serial must not make the user code required


def test_wait_until_connected_success(monkeypatch):
    monkeypatch.setattr(discover.time, "sleep", lambda _d: None)

    class _Alarm:
        def connected(self):
            return True

    assert discover._wait_until_connected(_Alarm(), attempts=3, delay=0) is True


def test_wait_until_connected_gives_up_after_attempts(monkeypatch):
    monkeypatch.setattr(discover.time, "sleep", lambda _d: None)
    calls = []

    class _Alarm:
        def connected(self):
            calls.append(1)
            return False

    assert discover._wait_until_connected(_Alarm(), attempts=4, delay=0) is False
    assert len(calls) == 4


def test_wait_until_connected_swallows_transient_errors(monkeypatch):
    monkeypatch.setattr(discover.time, "sleep", lambda _d: None)

    class _Alarm:
        def __init__(self):
            self.n = 0

        def connected(self):
            self.n += 1
            if self.n < 2:
                raise discover.RequestException("boom")
            return True

    assert discover._wait_until_connected(_Alarm(), attempts=5, delay=0) is True


def test_wait_until_connected_rejects_malformed_truthy(monkeypatch):
    # ``Alarm.connected()`` returns the raw JSON value with no coercion, so a
    # malformed truthy non-boolean (e.g. the string "false") must not be accepted
    # as connected; the check is strict (``is True``).
    monkeypatch.setattr(discover.time, "sleep", lambda _d: None)
    calls = []

    class _Alarm:
        def connected(self):
            calls.append(1)
            return "false"  # truthy but not a real connected boolean

    assert discover._wait_until_connected(_Alarm(), attempts=3, delay=0) is False
    assert len(calls) == 3


def test_main_rejects_nil_app_id():
    argv = [
        "--email",
        "a@b.c",
        "--password",
        "secret",
        "--app-id",
        "00000000-0000-0000-0000-000000000000",
    ]
    with pytest.raises(SystemExit) as excinfo:
        discover.main(argv)
    assert excinfo.value.code == 2


def test_main_rejects_invalid_app_id():
    argv = ["--email", "a@b.c", "--password", "secret", "--app-id", "not-a-uuid"]
    with pytest.raises(SystemExit) as excinfo:
        discover.main(argv)
    assert excinfo.value.code == 2


def test_main_canonicalizes_app_id(monkeypatch):
    # A valid but non-canonical UUID (braced/uppercase) must be canonicalized to
    # str(UUID) before connecting, so discovery uses the exact app_id the plugin
    # will later present to the cloud (the plugin stores str(uuid.UUID(app_id))).
    captured = {}

    class _Boom(Exception):
        pass

    def _fake_setup(hostname, app_id, api_version="latest"):
        captured["app_id"] = app_id
        raise _Boom()  # short-circuit main() right after construction

    monkeypatch.setattr(discover.visonic_alarm, "Setup", _fake_setup)
    argv = [
        "--email",
        "a@b.c",
        "--password",
        "secret",
        "--app-id",
        "{AABBCCDD-1122-3344-5566-778899AABBCC}",
    ]
    discover.main(argv)
    assert captured["app_id"] == "aabbccdd-1122-3344-5566-778899aabbcc"
