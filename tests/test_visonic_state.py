from __future__ import annotations

import pytest
from hbridge.plugins.visonic_alarm import (
    _DEFAULT_TRIGGERED_TOKENS,
    HK_AWAY,
    HK_DISARMED,
    HK_STAY,
    HK_TRIGGERED,
    classify_state,
)

T = set(_DEFAULT_TRIGGERED_TOKENS)


@pytest.mark.parametrize(
    "state,status,expected",
    [
        ("DISARM", "", HK_DISARMED),
        ("DISARMED", "", HK_DISARMED),
        ("HOME", "", HK_STAY),
        ("STAY", "", HK_STAY),
        ("ARMED_HOME", "", HK_STAY),
        ("AWAY", "", HK_AWAY),
        ("ARMED_AWAY", "", HK_AWAY),
        ("home", "", HK_STAY),  # case-insensitive
    ],
)
def test_settled_states(state, status, expected):
    c = classify_state(state, status, T)
    assert c.hk_state == expected
    assert c.known and not c.transitional


@pytest.mark.parametrize("token", ["ALARM", "TRIGGERED", "SIREN", "PANIC"])
def test_triggered(token):
    c = classify_state("AWAY", token, T)
    assert c.hk_state == HK_TRIGGERED


@pytest.mark.parametrize("token", ["EXIT_DELAY", "ENTRY_DELAY", "ARMING", "PENDING"])
def test_transitional(token):
    c = classify_state(token, "", T)
    assert c.transitional and c.known and c.hk_state is None


def test_unknown():
    c = classify_state("SOMETHING_NEW", "", T)
    assert not c.known and not c.transitional and c.hk_state is None


def test_non_string_fields_are_unknown_not_crash():
    # The upstream library copies state/status straight from the parsed JSON with
    # no type coercion, so a malformed cloud response could deliver a non-string
    # value. It must be classified as unknown (faulted) rather than raising.
    c = classify_state(123, None, T)  # type: ignore[arg-type]
    assert not c.known and not c.transitional and c.hk_state is None


def test_custom_triggered_tokens():
    c = classify_state("AWAY", "BURGLARY", {"BURGLARY"})
    assert c.hk_state == HK_TRIGGERED


def test_triggered_takes_priority_over_armed():
    c = classify_state("AWAY", "SIREN", T)
    assert c.hk_state == HK_TRIGGERED


@pytest.mark.parametrize("status", ["EXIT_DELAY", "ENTRY_DELAY", "ARMING"])
def test_transitional_status_takes_priority_over_settled_state(status):
    # The panel may already advertise the pending armed state while counting
    # down; the in-progress transition must win so the HomeKit display is not
    # flipped before the change completes.
    c = classify_state("AWAY", status, T)
    assert c.transitional and c.known and c.hk_state is None
