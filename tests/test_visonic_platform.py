from __future__ import annotations

import logging
import os
import shutil
import tempfile

import pytest
from hbridge import _compat

_compat.apply()

from hbridge.config import ConfigError  # noqa: E402
from hbridge.plugins.visonic_alarm import (  # noqa: E402
    VisonicAlarmAccessory,
    VisonicAlarmPlatform,
)
from pyhap.accessory_driver import AccessoryDriver  # noqa: E402

_VALID = {
    "platform": "visonic_alarm",
    "hostname": "visonic.example",
    "app_id": "3f2504e0-4f89-41d3-9a0c-0305e82c3301",
    "panel_serial": "1234ABCD",
    "user_email": "user@example.com",
    "user_password": "s3cret",
    "user_code": "0000",
}


@pytest.fixture(scope="module")
def driver():
    tmpdir = tempfile.mkdtemp(prefix="hbridge-plat-")
    drv = AccessoryDriver(port=0, persist_file=os.path.join(tmpdir, "accessory.state"))
    yield drv
    drv.loop.close()
    shutil.rmtree(tmpdir, ignore_errors=True)


def _platform(driver, **overrides):
    cfg = {**_VALID, **overrides}
    return VisonicAlarmPlatform(driver, cfg, logging.getLogger("t"))


def test_valid_config_defaults(driver):
    validated = _platform(driver)._validated_config()
    assert validated["night_arm"] == "home"
    assert validated["partition"] == -1
    assert validated["poll_interval"] == 15
    assert "succeeded" in validated["process_success_tokens"]
    assert "failed" in validated["process_failure_tokens"]


def test_overlapping_process_tokens_rejected(driver):
    with pytest.raises(ConfigError, match="must not share tokens"):
        _platform(
            driver,
            process_success_states=["done", "shared"],
            process_failure_states=["failed", "SHARED"],
        )._validated_config()


def test_missing_required_fields(driver):
    plat = VisonicAlarmPlatform(
        driver, {"platform": "visonic_alarm"}, logging.getLogger("t")
    )
    with pytest.raises(ConfigError, match="Missing parameters"):
        plat._validated_config()


def test_invalid_app_id(driver):
    with pytest.raises(ConfigError, match="app_id"):
        _platform(driver, app_id="not-a-uuid")._validated_config()


def test_nil_app_id_rejected(driver):
    with pytest.raises(ConfigError, match="nil/placeholder"):
        _platform(
            driver, app_id="00000000-0000-0000-0000-000000000000"
        )._validated_config()


def test_unknown_key_rejected(driver):
    with pytest.raises(ConfigError, match="Unknown parameters"):
        _platform(driver, bogus_key="x")._validated_config()


def test_numeric_user_code_rejected(driver):
    # YAML parses an unquoted 0000 as the int 0 (losing leading zeros); it must
    # be rejected with a hint to quote it rather than silently mangled.
    with pytest.raises(ConfigError, match="user_code must be a quoted string"):
        _platform(driver, user_code=0)._validated_config()


def test_numeric_credential_value_not_leaked(driver):
    # The ConfigError is logged to the service journal, so a numeric credential
    # must never be echoed back in the message.
    with pytest.raises(ConfigError) as excinfo:
        _platform(driver, user_password=12345)._validated_config()
    assert "12345" not in str(excinfo.value)
    assert "your-value" in str(excinfo.value)


def test_empty_credential_rejected(driver):
    with pytest.raises(ConfigError, match="user_password must not be empty"):
        _platform(driver, user_password="   ")._validated_config()


def test_hostname_with_scheme_rejected(driver):
    with pytest.raises(ConfigError, match="hostname must be a bare host"):
        _platform(
            driver, hostname="https://visonic.example/rest_api"
        )._validated_config()


def test_hostname_with_userinfo_or_query_rejected(driver):
    for bad in ("user@visonic.example", "visonic.example?x=1", "visonic.example#f"):
        with pytest.raises(ConfigError, match="hostname must be a bare host"):
            _platform(driver, hostname=bad)._validated_config()


def test_hostname_with_backslash_rejected(driver):
    # Requests/urllib treat a backslash as a path separator
    # (``host\seg`` -> ``https://host/%5Cseg/...``), so it must be rejected like a
    # forward slash to keep the URL a bare host.
    with pytest.raises(ConfigError, match="hostname must be a bare host"):
        _platform(driver, hostname="visonic.example\\evil")._validated_config()


def test_hostname_with_square_brackets_rejected(driver):
    # Square brackets are the URL delimiters for an IPv6 literal; in a bare host
    # Requests raises InvalidURL (a transient-looking RequestException the
    # reconnect loop would retry forever), so reject them up front as a bare-host
    # violation.
    for bad in ("bad[host", "host]x", "[visonic.example]"):
        with pytest.raises(ConfigError, match="hostname must be a bare host"):
            _platform(driver, hostname=bad)._validated_config()


def test_hostname_with_percent_rejected(driver):
    # A percent sign starts a URL percent-encoded octet; in a bare host Requests
    # raises InvalidURL (a transient-looking RequestException the reconnect loop
    # would retry forever), so reject it up front as a bare-host violation.
    for bad in ("a%b.example", "visonic.example%2f"):
        with pytest.raises(ConfigError, match="hostname must be a bare host"):
            _platform(driver, hostname=bad)._validated_config()


def test_hostname_userinfo_not_echoed(driver):
    # Embedded userinfo (``user:secret@host``) is a credential; the rejection
    # message must redact it rather than leak it into the service journal.
    with pytest.raises(ConfigError) as excinfo:
        _platform(driver, hostname="admin:s3cret@visonic.example")._validated_config()
    message = str(excinfo.value)
    assert "s3cret" not in message
    assert "admin" not in message
    assert "***@visonic.example" in message


def test_hostname_with_non_numeric_port_rejected(driver):
    with pytest.raises(ConfigError, match="hostname port must be"):
        _platform(driver, hostname="visonic.example:abc")._validated_config()


def test_hostname_ipv6_literal_rejected(driver):
    # The upstream library builds ``https://<hostname>/...`` without bracketing,
    # so an IPv6 literal (multiple colons) is unsupported and must be rejected
    # rather than mis-parsed as ``host=':'`` / ``port='1'``.
    with pytest.raises(ConfigError, match="IPv6 literals are not supported"):
        _platform(driver, hostname="::1")._validated_config()
    with pytest.raises(ConfigError, match="IPv6 literals are not supported"):
        _platform(driver, hostname="fe80::1")._validated_config()


def test_hostname_is_trimmed_in_validated_output(driver):
    validated = _platform(driver, hostname="  visonic.example  ")._validated_config()
    assert validated["hostname"] == "visonic.example"


def test_hostname_with_empty_label_rejected(driver):
    # Structurally invalid names that can never resolve (a bare dot, a leading
    # dot or consecutive dots) are permanent typos, so they must fail fast as a
    # ConfigError rather than leave the reconnect loop retrying forever.
    for bad in (".", "example..com", ".visonic.example", "visonic..example:443"):
        with pytest.raises(ConfigError, match="empty DNS label"):
            _platform(driver, hostname=bad)._validated_config()


def test_hostname_trailing_dot_fqdn_accepted(driver):
    # A single trailing dot is the valid fully-qualified-domain root and must be
    # accepted, not mistaken for an empty label.
    validated = _platform(driver, hostname="visonic.example.")._validated_config()
    assert validated["hostname"] == "visonic.example."


def test_hostname_with_overlong_label_rejected(driver):
    # A DNS label longer than 63 octets is rejected by urllib3's IDNA encoding
    # (``host.encode('idna')``) as a LocationParseError, which Requests resurfaces
    # as an InvalidURL -- a transient-looking error the reconnect loop would retry
    # forever. Reject it up front as a permanent ConfigError instead.
    bad = "a" * 64 + ".example.com"
    with pytest.raises(ConfigError, match="63-octet limit"):
        _platform(driver, hostname=bad)._validated_config()


def test_hostname_with_max_label_accepted(driver):
    # A label of exactly 63 octets is the DNS maximum and must still be accepted.
    ok = "a" * 63 + ".example.com"
    validated = _platform(driver, hostname=ok)._validated_config()
    assert validated["hostname"] == ok


def test_hostname_exceeding_total_length_rejected(driver):
    # A name longer than 253 octets (presentation form) can never be encoded in a
    # DNS query, so it always fails resolution and the reconnect loop would retry
    # forever. It must be rejected up front even when every individual label is
    # within the 63-octet limit.
    bad = ".".join(["a" * 63, "a" * 63, "a" * 63, "a" * 62])  # 254 octets
    assert len(bad) == 254
    with pytest.raises(ConfigError, match="253-octet DNS name limit"):
        _platform(driver, hostname=bad)._validated_config()


def test_hostname_at_total_length_limit_accepted(driver):
    # Exactly 253 octets is the presentation-form maximum and must be accepted.
    ok = ".".join(["a" * 63, "a" * 63, "a" * 63, "a" * 61])  # 253 octets
    assert len(ok) == 253
    validated = _platform(driver, hostname=ok)._validated_config()
    assert validated["hostname"] == ok


def test_hostname_unicode_separator_canonicalized(driver):
    # A Unicode label separator (U+3002 IDEOGRAPHIC FULL STOP) IDNA-encodes cleanly
    # but Requests rejects it verbatim, so the validated hostname must be handed
    # back in its canonical ASCII form to stay usable by the HTTP client (otherwise
    # the reconnect loop would retry a permanently unparseable host forever).
    validated = _platform(driver, hostname="example\u3002com")._validated_config()
    assert validated["hostname"] == "example.com"


def test_hostname_idn_canonicalized_to_punycode(driver):
    # An internationalised domain name is returned in its ASCII punycode form so the
    # library can actually connect to it.
    validated = _platform(driver, hostname="m\u00fcnchen.de")._validated_config()
    assert validated["hostname"] == "xn--mnchen-3ya.de"


def test_hostname_idn_uses_uts46_not_idna2003(driver):
    # Requests IDNA-encodes a non-ASCII host with the modern ``idna`` package
    # (UTS-46), which maps ``ß`` verbatim, whereas the stdlib IDNA-2003 codec would
    # fold it to ``ss`` -- a *different* domain. Canonicalization must match Requests
    # (``xn--fa-hia.de``), not the stdlib codec (``fass.de``), or the plugin would
    # send credentials to the wrong host.
    validated = _platform(driver, hostname="fa\u00df.de")._validated_config()
    assert validated["hostname"] == "xn--fa-hia.de"


def test_hostname_uninencodable_unicode_rejected(driver):
    # A non-ASCII name the ``idna`` package cannot encode (Requests would raise
    # InvalidURL for it) is a permanently unusable host and must be rejected up front.
    with pytest.raises(ConfigError, match="international host name"):
        _platform(driver, hostname="\U0001f600.example")._validated_config()


def test_hostname_leading_wildcard_rejected(driver):
    # A leading '*' (a TLS wildcard pattern) is ASCII and passes the label-length
    # check, but Requests rejects host.startswith(('*', '.')) with InvalidURL -- a
    # transient-looking error the reconnect loop would retry forever -- so it must
    # be rejected up front.
    with pytest.raises(ConfigError, match="wildcard"):
        _platform(driver, hostname="*.foo.com")._validated_config()


def test_hostname_interior_asterisk_accepted(driver):
    # Only a *leading* '*' is a permanent parse failure; an interior '*' merely
    # fails DNS like an ordinary typo, so (per the hyphen-placement rationale) it is
    # left to the normal transient-retry path rather than rejected as a ConfigError.
    ok = "foo.b*r.com"
    assert _platform(driver, hostname=ok)._validated_config()["hostname"] == ok


def test_hostname_ascii_preserved_with_port_and_root(driver):
    # Pure-ASCII names, including a port and the trailing FQDN root, must survive
    # canonicalization byte-for-byte (the idna codec does not touch ASCII labels).
    validated = _platform(driver, hostname="Example.COM.:8443")._validated_config()
    assert validated["hostname"] == "Example.COM.:8443"


def test_app_id_is_canonicalized_in_validated_output(driver):
    # The app_id is validated as a UUID but must be returned in canonical form so
    # the exact string sent to the cloud is deterministic regardless of the input
    # casing/format (upper-case here) rather than echoed back verbatim.
    validated = _platform(
        driver, app_id="3F2504E0-4F89-41D3-9A0C-0305E82C3301"
    )._validated_config()
    assert validated["app_id"] == "3f2504e0-4f89-41d3-9a0c-0305e82c3301"


def test_rest_version_is_trimmed_in_validated_output(driver):
    validated = _platform(driver, rest_version="  10.0  ")._validated_config()
    assert validated["rest_version"] == "10.0"


def test_email_and_serial_are_trimmed_but_secrets_are_not(driver):
    # panel_serial and user_email are identifiers with no legitimate surrounding
    # whitespace, so they are trimmed; user_password and user_code may contain
    # intentional whitespace and must be preserved exactly.
    validated = _platform(
        driver,
        panel_serial="  1234ABCD  ",
        user_email="  user@example.com \n",
        user_password="  secret ",
        user_code="  0000 ",
    )._validated_config()
    assert validated["panel_serial"] == "1234ABCD"
    assert validated["user_email"] == "user@example.com"
    assert validated["user_password"] == "  secret "
    assert validated["user_code"] == "  0000 "


def test_triggered_states_empty_rejected(driver):
    with pytest.raises(ConfigError, match="triggered_states must not be empty"):
        _platform(driver, triggered_states=["  "])._validated_config()


def test_invalid_night_arm(driver):
    with pytest.raises(ConfigError, match="night_arm"):
        _platform(driver, night_arm="sleep")._validated_config()


def test_invalid_partition(driver):
    with pytest.raises(ConfigError, match="partition"):
        _platform(driver, partition="left")._validated_config()


def test_poll_interval_too_low(driver):
    with pytest.raises(ConfigError, match="poll_interval must be at least"):
        _platform(driver, poll_interval=2)._validated_config()


def test_poll_interval_too_high(driver):
    # An absurd interval would make ``threading.Event.wait`` raise OverflowError
    # and fault the worker in a loop, so it is capped at a day.
    with pytest.raises(ConfigError, match="poll_interval must be at most"):
        _platform(driver, poll_interval=10**12)._validated_config()


def test_poll_interval_max_accepted(driver):
    validated = _platform(driver, poll_interval=86400)._validated_config()
    assert validated["poll_interval"] == 86400


def test_float_partition_rejected(driver):
    # A float such as 1.9 must not be silently truncated to 1.
    with pytest.raises(ConfigError, match="partition must be an integer"):
        _platform(driver, partition=1.9)._validated_config()


def test_float_poll_interval_rejected(driver):
    with pytest.raises(ConfigError, match="poll_interval must be an integer"):
        _platform(driver, poll_interval=15.5)._validated_config()


def test_bool_poll_interval_rejected(driver):
    with pytest.raises(ConfigError, match="poll_interval must be an integer"):
        _platform(driver, poll_interval=True)._validated_config()


def test_invalid_poll_interval_type(driver):
    with pytest.raises(ConfigError, match="poll_interval must be an integer"):
        _platform(driver, poll_interval="soon")._validated_config()


def test_triggered_states_must_be_list_of_strings(driver):
    with pytest.raises(ConfigError, match="triggered_states"):
        _platform(driver, triggered_states=[1, 2])._validated_config()


def test_triggered_states_override(driver):
    validated = _platform(driver, triggered_states=["boom"])._validated_config()
    assert validated["triggered_tokens"] == {"BOOM"}


def test_process_success_states_override(driver):
    validated = _platform(
        driver, process_success_states=["Armed_OK"]
    )._validated_config()
    assert validated["process_success_tokens"] == {"armed_ok"}


def test_process_states_must_be_list_of_strings(driver):
    with pytest.raises(ConfigError, match="process_success_states"):
        _platform(driver, process_success_states="ok")._validated_config()


def test_process_states_not_empty(driver):
    with pytest.raises(ConfigError, match="must not be empty"):
        _platform(driver, process_failure_states=["   "])._validated_config()


def test_accessories_builds_accessory(driver):
    plat = _platform(driver, process_success_states=["yep"])
    accessories = plat.accessories()
    assert len(accessories) == 1
    acc = accessories[0]
    assert isinstance(acc, VisonicAlarmAccessory)
    assert acc.process_success_tokens == {"yep"}
    # Credentials must reach the client as strings even when numeric-looking.
    assert acc.client._user_code == "0000"
