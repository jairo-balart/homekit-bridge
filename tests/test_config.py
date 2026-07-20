from __future__ import annotations

import pytest
import yaml
from hbridge.config import (
    _FORBIDDEN_PINS,
    _PIN_PATTERN,
    ConfigError,
    _expand_env,
    _StrictSafeLoader,
    _validate_pin,
    generate_pin,
    load_config,
)


def _write(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_missing_file():
    with pytest.raises(FileNotFoundError):
        load_config("/nonexistent/config.yaml")


def test_valid_minimal(tmp_path):
    cfg = load_config(_write(tmp_path, "bridge:\n  pin: '031-45-712'\n"))
    assert cfg["bridge"]["pin"] == "031-45-712"
    assert cfg["platforms"] == []
    # Defaults are written back so downstream consumers see a consistent dict.
    assert cfg["bridge"]["name"] == "PyBridge"
    assert cfg["bridge"]["persist_file"] == "data/accessory.state"
    assert cfg["bridge"]["port"] == 51826


def test_unknown_root_key_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, "bridge:\n  pin: '031-45-712'\ntypo: 1\n"))


def test_unknown_bridge_key_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, "bridge:\n  pin: '031-45-712'\n  prot: 51826\n"))


def test_invalid_yaml_wrapped_as_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, "bridge: {pin: '031-45-712'\n"))


def test_root_not_mapping(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, "- just\n- a\n- list\n"))


def test_empty_file_missing_bridge(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, "\n"))


@pytest.mark.parametrize(
    "pin",
    ["123-45-678", "876-54-321", "111-11-111", "12345678", "31-45-712", "abc-de-fgh"],
)
def test_invalid_pins(tmp_path, pin):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, f"bridge:\n  pin: '{pin}'\n"))


def test_generate_pin_is_always_valid():
    # Every generated PIN must match the HomeKit format, avoid the forbidden
    # trivial/sequential codes, and pass the project's own validator.
    for _ in range(200):
        pin = generate_pin()
        assert _PIN_PATTERN.match(pin)
        assert pin not in _FORBIDDEN_PINS
        _validate_pin(pin)  # raises ConfigError if invalid


def test_port_out_of_range(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, "bridge:\n  pin: '031-45-712'\n  port: 70000\n"))


def test_port_bool_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, "bridge:\n  pin: '031-45-712'\n  port: true\n"))


def test_platforms_must_be_list(tmp_path):
    with pytest.raises(ConfigError):
        load_config(
            _write(tmp_path, "bridge:\n  pin: '031-45-712'\nplatforms:\n  a: b\n")
        )


def test_platform_entry_must_be_mapping(tmp_path):
    text = "bridge:\n  pin: '031-45-712'\nplatforms:\n  - just-a-string\n"
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, text))


def test_platform_entry_needs_platform_key(tmp_path):
    text = "bridge:\n  pin: '031-45-712'\nplatforms:\n  - name: x\n"
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, text))


def test_env_expansion_string(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_PW", "secret")
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    password: '${MY_PW}'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["password"] == "secret"


def test_env_expansion_preserves_int(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_PORT", "51999")
    text = "bridge:\n  pin: '031-45-712'\n  port: ${MY_PORT}\n"
    cfg = load_config(_write(tmp_path, text))
    assert cfg["bridge"]["port"] == 51999
    assert isinstance(cfg["bridge"]["port"], int)


def test_env_expansion_keeps_leading_zero_secret(tmp_path, monkeypatch):
    # Regression: a numeric-looking secret with leading zeros must NOT be
    # coerced to an int (0000 -> 0) or reinterpreted as octal (0134 -> 92).
    monkeypatch.setenv("MY_CODE", "0134")
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    user_code: '${MY_CODE}'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["user_code"] == "0134"
    assert isinstance(cfg["platforms"][0]["user_code"], str)


def test_env_expansion_all_zero_code_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_CODE", "0000")
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    user_code: '${MY_CODE}'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["user_code"] == "0000"


def test_env_expansion_numeric_password_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("MY_PW", "12345678")
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    user_password: '${MY_PW}'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["user_password"] == "12345678"
    assert isinstance(cfg["platforms"][0]["user_password"], str)


def test_port_from_env_string_coerced(tmp_path, monkeypatch):
    monkeypatch.setenv("HK_PORT", "52000")
    text = "bridge:\n  pin: '031-45-712'\n  port: '${HK_PORT}'\n"
    cfg = load_config(_write(tmp_path, text))
    assert cfg["bridge"]["port"] == 52000
    assert isinstance(cfg["bridge"]["port"], int)


def test_port_non_numeric_string_rejected(tmp_path):
    with pytest.raises(ConfigError):
        load_config(
            _write(tmp_path, "bridge:\n  pin: '031-45-712'\n  port: 'not-a-port'\n")
        )


def test_env_default_used_when_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("MISSING_VAR", raising=False)
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    val: '${MISSING_VAR:-fallback}'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["val"] == "fallback"


def test_env_missing_without_default_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("MISSING_VAR", raising=False)
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    val: '${MISSING_VAR}'\n"
    )
    with pytest.raises(ConfigError):
        load_config(_write(tmp_path, text))


def test_env_default_used_when_empty(tmp_path, monkeypatch):
    # POSIX ${VAR:-default} semantics: an empty variable falls back to default.
    monkeypatch.setenv("EMPTY_VAR", "")
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    val: '${EMPTY_VAR:-fallback}'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["val"] == "fallback"


def test_env_nested_reference_in_default_rejected(monkeypatch):
    # A nested ``${...}`` inside a ``:-`` default is unsupported: the default is
    # delimited by the first ``}``, so the nested reference's own closing brace is
    # consumed as the default terminator, leaving a stray ``}`` that silently
    # corrupts the value (``${OUTER:-${INNER}}`` expands to ``chosen}`` when
    # OUTER is set). It must be rejected rather than baked into a credential/path.
    monkeypatch.setenv("OUTER", "chosen")
    monkeypatch.setenv("INNER", "innerval")
    with pytest.raises(ConfigError, match=r"[Nn]ested"):
        _expand_env("${OUTER:-${INNER}}")


def test_env_nested_reference_in_default_rejected_when_outer_unset(monkeypatch):
    # The rejection is on the template, so it fires regardless of whether the
    # outer variable is set (the construct is ambiguous either way).
    monkeypatch.delenv("OUTER", raising=False)
    monkeypatch.setenv("INNER", "innerval")
    with pytest.raises(ConfigError, match=r"[Nn]ested"):
        _expand_env("${OUTER:-${INNER}}")


def test_env_malformed_reference_rejected(tmp_path, monkeypatch):
    # A reference with an invalid variable name never matches and would survive
    # verbatim; that must be rejected rather than silently baked in.
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    val: '${1BAD}'\n"
    )
    with pytest.raises(ConfigError, match=r"[Mm]alformed or unresolved"):
        load_config(_write(tmp_path, text))


def test_env_embedded_in_string(tmp_path, monkeypatch):
    monkeypatch.setenv("HOST", "example.com")
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    url: 'https://${HOST}/api'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["url"] == "https://example.com/api"


def test_literal_bare_brace_in_secret_allowed(tmp_path, monkeypatch):
    # A secret may legitimately contain a bare ``${`` (no closing brace); only a
    # complete unresolved ``${...}`` expression is malformed.
    text = (
        "bridge:\n  pin: '031-45-712'\nplatforms:\n"
        "  - platform: p\n    password: 'p${ss'\n"
    )
    cfg = load_config(_write(tmp_path, text))
    assert cfg["platforms"][0]["password"] == "p${ss"


def test_duplicate_key_rejected(tmp_path):
    text = "bridge:\n  pin: '031-45-712'\n  pin: '031-45-999'\n"
    with pytest.raises(ConfigError, match=r"[Dd]uplicate"):
        load_config(_write(tmp_path, text))


def test_non_string_key_rejected(tmp_path):
    text = "bridge:\n  pin: '031-45-712'\n1: value\n"
    with pytest.raises(ConfigError, match=r"[Kk]eys must be strings"):
        load_config(_write(tmp_path, text))


def test_merge_key_override_allowed(tmp_path):
    # ``<<`` merge with an explicit override is idiomatic YAML and must not be
    # mistaken for a duplicate key. Exercised via the loader directly so an
    # anchor holder doesn't trip the unknown-root-key check.
    text = "base: &b {a: 1, b: 2}\nmerged:\n  <<: *b\n  b: 99\n"
    data = yaml.load(text, _StrictSafeLoader)
    assert data["merged"] == {"a": 1, "b": 99}


def test_duplicate_key_still_rejected_with_merge(tmp_path):
    text = "m:\n  a: 1\n  a: 2\n"
    with pytest.raises(ConfigError, match=r"[Dd]uplicate"):
        yaml.load(text, _StrictSafeLoader)


def test_merged_non_string_key_rejected(tmp_path):
    # A non-string key merged in via ``<<`` bypasses the per-key-node check
    # (merge keys are skipped there) but is flattened into the result; it must
    # still be rejected rather than crashing later code that assumes string keys.
    text = "m:\n  <<: {1: inherited}\n  a: 2\n"
    with pytest.raises(ConfigError, match=r"[Kk]eys must be strings"):
        yaml.load(text, _StrictSafeLoader)


def test_pin_with_unicode_digits_rejected(tmp_path):
    # Arabic-Indic digits satisfy a naive ``\d`` regex but cannot be ASCII
    # encoded for HAP; they must be rejected as an invalid PIN, not crash later.
    text = "bridge:\n  pin: '\u0660\u0663\u0661-\u0664\u0665-\u0667\u0661\u0662'\n"
    with pytest.raises(ConfigError, match="pin"):
        load_config(_write(tmp_path, text))


def test_invalid_pin_value_not_echoed(tmp_path):
    # The pairing PIN is a credential; a malformed value must not be echoed into
    # the ConfigError (and thus the service journal), matching the non-string and
    # secret-credential redaction elsewhere.
    text = "bridge:\n  pin: '031-45-7999'\n"  # right shape, extra digit
    with pytest.raises(ConfigError) as excinfo:
        load_config(_write(tmp_path, text))
    assert "031-45-7999" not in str(excinfo.value)


def test_env_value_containing_braces_is_preserved(monkeypatch):
    # An env var whose *value* legitimately contains ${...} must be substituted
    # verbatim, not rejected as an unresolved reference (the malformed-reference
    # check runs on the template, not the expanded result).
    monkeypatch.setenv("SECRET_WITH_BRACES", "pa${ss}word")
    assert _expand_env("${SECRET_WITH_BRACES}") == "pa${ss}word"


def test_malformed_reference_in_template_still_rejected():
    # A bad reference in the template itself is still caught.
    with pytest.raises(ConfigError, match=r"[Mm]alformed or unresolved"):
        _expand_env("${BAD NAME}")


def test_recursive_alias_is_config_error():
    # A recursive YAML alias produces a self-referential structure; expanding it
    # must raise a clean ConfigError rather than overflowing the stack with a
    # RecursionError that escapes the load boundary.
    recursive: dict[str, object] = {}
    recursive["self"] = recursive
    with pytest.raises(ConfigError, match=r"[Rr]ecursive"):
        _expand_env(recursive)


def test_shared_non_recursive_node_is_allowed():
    # The same object appearing under two sibling keys (a non-recursive anchor
    # reuse) must NOT be mistaken for a cycle.
    shared = {"value": "${MISSING:-ok}"}
    result = _expand_env({"a": shared, "b": shared})
    assert result == {"a": {"value": "ok"}, "b": {"value": "ok"}}
