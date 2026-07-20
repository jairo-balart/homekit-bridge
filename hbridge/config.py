"""Configuration loading and validation.

The configuration is a YAML document with optional environment-variable
expansion. This module is responsible for:

* reading the file,
* expanding ``${VAR}`` / ``${VAR:-default}`` references from the environment,
  always substituting them as **text** so that secrets (panel codes, passwords)
  are never silently coerced to another type, and
* validating the document against a strict schema so that misconfiguration is
  reported with a clear, actionable message instead of a late, cryptic crash.

Fields that must be numeric (e.g. ``bridge.port``) are coerced explicitly by the
validators, which accept either a native YAML integer or a digit string. This
keeps type coercion out of the generic expansion path, where it previously
corrupted values such as ``0000`` (→ ``0``) or ``0134`` (parsed as octal ``92``).
"""

from __future__ import annotations

import os
import re
import secrets
from typing import Any, cast

import yaml


class ConfigError(ValueError):
    """Raised when the configuration file is malformed or invalid."""


class _StrictSafeLoader(yaml.SafeLoader):
    """YAML loader that rejects duplicate and non-string mapping keys.

    ``yaml.safe_load`` silently keeps the last of any duplicated key and happily
    builds non-string keys (``1:`` / ``true:``). For a security-relevant config
    both are dangerous: a duplicated ``pin`` or credential could hide the value
    actually used, and a non-string key later breaks strict unknown-key checks
    with an opaque ``TypeError``. This loader turns both into a clear
    :class:`ConfigError`.

    Only *explicit* duplicate keys are rejected: a ``<<:`` merge key that
    overrides an inherited value is idiomatic YAML, so the standard flattening
    (which lets explicit keys win over merged ones) is preserved by delegating
    the actual construction to the base loader after the up-front checks.
    """

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, _value_node in node.value:
            # ``<<`` merge keys are expanded by the base loader; they are not
            # user keys, so skip them (a merged key later overridden explicitly
            # must not count as a duplicate).
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConfigError(
                    f"Configuration keys must be strings; got {key!r} "
                    f"({type(key).__name__}) at line {key_node.start_mark.line + 1}"
                )
            if key in seen:
                raise ConfigError(
                    f"Duplicate configuration key '{key}' at line "
                    f"{key_node.start_mark.line + 1}"
                )
            seen.add(key)
        mapping = cast("dict[Any, Any]", super().construct_mapping(node, deep=deep))
        # ``<<`` merge keys are skipped above (they are not user keys), but the
        # base loader flattens their mapping's keys into the result. Validate the
        # final keys too so a non-string key merged in from an anchored mapping
        # (e.g. ``<<: {1: x}``) cannot slip through and later crash code that
        # assumes string keys.
        for key in mapping:
            if not isinstance(key, str):
                raise ConfigError(
                    f"Configuration keys must be strings; got {key!r} "
                    f"({type(key).__name__}) at line {node.start_mark.line + 1}"
                )
        return mapping


# ``${NAME}`` or ``${NAME:-default}``. Variable names follow the POSIX shell
# convention; the optional ``:-`` introduces a literal default value.
_ENV_PATTERN = re.compile(
    r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?::-(?P<default>[^}]*))?\}"
)

# A ``${...}`` brace expression in the *template* that the well-formed pattern
# above did not consume is a malformed or unresolved reference (bad variable
# name, etc.). A bare ``$`` or ``${`` without a closing brace is left alone so
# secrets may legitimately contain those. The check runs on the template (with
# valid references removed) rather than on the expanded result, so a secret
# whose value legitimately contains ``${...}`` is never rejected.
_UNRESOLVED_ENV_PATTERN = re.compile(r"\$\{[^}]*\}")

# HomeKit setup codes must match ``XXX-XX-XXX`` and Apple forbids trivial codes.
_PIN_PATTERN = re.compile(r"^[0-9]{3}-[0-9]{2}-[0-9]{3}$")
_FORBIDDEN_PINS = {
    "000-00-000",
    "111-11-111",
    "222-22-222",
    "333-33-333",
    "444-44-444",
    "555-55-555",
    "666-66-666",
    "777-77-777",
    "888-88-888",
    "999-99-999",
    "123-45-678",
    "876-54-321",
}


def _lookup(name: str, default: str | None) -> str:
    # ``${VAR:-default}`` mirrors POSIX shell semantics: the default is used when
    # the variable is unset *or* set-but-empty. A bare ``${VAR}`` (no default)
    # requires the variable to be defined but may legitimately expand to "".
    # A default cannot itself contain a literal ``}`` (it is delimited by the
    # closing brace) nor a nested ``${...}`` reference: the closing brace of a
    # nested reference would be mis-read as the default's own terminator and
    # silently corrupt the result (e.g. ``${OUTER:-${INNER}}`` expanding to
    # ``chosen}`` when ``OUTER`` is set), so ``_expand_env`` rejects a nested
    # reference in a default outright. For a fallback that needs another
    # variable's value (or a literal ``}``), put it in its own environment
    # variable and reference that variable directly (``${OTHER}``, whose *value*
    # may contain anything).
    value = os.environ.get(name)
    if default is not None:
        return value if value else default
    if value is not None:
        return value
    raise ConfigError(
        f"Environment variable '{name}' referenced in the configuration is not "
        f"defined (and no ${{{name}:-default}} fallback was provided)"
    )


def _expand_env(
    value: Any, path: str = "config", _seen: frozenset[int] | None = None
) -> Any:
    """Recursively expand ``${VAR}`` references, always as text.

    Substitutions are performed as strings so that a value like
    ``user_code: "${VISONIC_USER_CODE}"`` is never reinterpreted (a code of
    ``0000`` must stay ``"0000"``, not become the integer ``0``). Fields that
    need to be numeric are coerced explicitly by their validators.

    A ``${...}`` brace expression in the *template* that is not a well-formed
    reference (bad variable name) would otherwise be silently baked into a
    credential or path, so it is rejected. The check runs on the template, not
    on the expanded result, so a secret whose value legitimately contains
    ``${...}`` is preserved verbatim. A bare ``$`` or ``${`` without a closing
    brace is left untouched so secrets may contain it. A nested ``${...}``
    reference inside a ``:-`` default is likewise rejected: its closing brace is
    ambiguous (it would be read as the default's terminator) and would corrupt
    the expansion.

    ``path`` tracks the position within the configuration (e.g.
    ``config.platforms[0].user_password``) so a malformed reference can be
    reported by location without ever echoing the value, which may be a secret.

    ``_seen`` tracks the identities of containers on the current recursion path
    so a recursive YAML alias (a node referencing an ancestor) is rejected with a
    ``ConfigError`` instead of overflowing the stack with a ``RecursionError``.
    """
    if isinstance(value, str):

        def repl(match: re.Match[str]) -> str:
            return _lookup(match.group("name"), match.group("default"))

        # A nested ``${...}`` reference inside a ``:-`` default is unsupported and
        # dangerous: the default group is delimited by the first ``}``, so the
        # nested reference's own closing brace is consumed as the default's
        # terminator, leaving a stray ``}`` that silently corrupts the expansion
        # (``${OUTER:-${INNER}}`` yields ``chosen}`` when ``OUTER`` is set).
        # Reject it explicitly rather than bake a corrupted credential or path.
        for _match in _ENV_PATTERN.finditer(value):
            _default = _match.group("default")
            if _default is not None and "${" in _default:
                raise ConfigError(
                    f"Nested '${{...}}' reference inside a default value is not "
                    f"supported in {path}; put the fallback in its own "
                    "environment variable and reference it directly (the value "
                    "is not shown as it may contain a secret)"
                )

        # Detect malformed references on the template: strip the well-formed
        # ``${NAME}`` / ``${NAME:-default}`` references, then any surviving
        # complete brace pair is a bad reference. Checking the template (rather
        # than the substituted string) means an expanded secret that itself
        # contains ``${...}`` is never mistaken for an unresolved reference.
        leftover = _ENV_PATTERN.sub("", value)
        if _UNRESOLVED_ENV_PATTERN.search(leftover):
            raise ConfigError(
                f"Malformed or unresolved environment reference in {path}; use "
                "${NAME} or ${NAME:-default} with a valid variable name (the "
                "value is not shown as it may contain a secret)"
            )
        return _ENV_PATTERN.sub(repl, value)
    if isinstance(value, (list, dict)):
        if _seen is not None and id(value) in _seen:
            raise ConfigError(
                f"Recursive alias detected in {path}; the configuration must not "
                "reference itself"
            )
        seen = (_seen or frozenset()) | {id(value)}
        if isinstance(value, list):
            return [
                _expand_env(item, f"{path}[{i}]", seen) for i, item in enumerate(value)
            ]
        return {
            key: _expand_env(item, f"{path}.{key}", seen) for key, item in value.items()
        }
    return value


def generate_pin() -> str:
    """Return a cryptographically-random, valid HomeKit setup PIN.

    The result always matches ``XXX-XX-XXX`` and is guaranteed not to be one of
    the trivial/sequential codes Apple forbids (:data:`_FORBIDDEN_PINS`), so it
    passes :func:`_validate_pin` unconditionally. This backs the documented
    ``hbridge --gen-pin`` helper referenced by ``.env.example`` so a user can
    never be handed a code that the bridge would then reject at startup.
    """
    while True:
        digits = secrets.randbelow(10**8)
        pin = f"{digits // 100000:03d}-{digits // 1000 % 100:02d}-{digits % 1000:03d}"
        if pin not in _FORBIDDEN_PINS:
            return pin


def _validate_pin(pin: Any) -> None:
    if not isinstance(pin, str):
        raise ConfigError(
            "bridge.pin must be a quoted string in the form 'XXX-XX-XXX' "
            f"(got {type(pin).__name__}); quote it in YAML to avoid "
            "misinterpretation"
        )
    if not _PIN_PATTERN.match(pin):
        raise ConfigError(
            "bridge.pin is not a valid HomeKit code; it must match the pattern "
            "XXX-XX-XXX (e.g. 031-45-712). The value is not echoed because it is "
            "a pairing credential."
        )
    if pin in _FORBIDDEN_PINS:
        raise ConfigError(
            "bridge.pin is a code forbidden by Apple (trivial or sequential); "
            "choose a unique random code (e.g. run 'hbridge --gen-pin')"
        )


_ALLOWED_BRIDGE_KEYS = frozenset({"pin", "port", "name", "persist_file"})
_ALLOWED_ROOT_KEYS = frozenset({"bridge", "platforms"})


def _validate_bridge(bridge: Any) -> None:
    if not isinstance(bridge, dict):
        raise ConfigError("The 'bridge' section must be a mapping")
    unknown = set(bridge) - _ALLOWED_BRIDGE_KEYS
    if unknown:
        raise ConfigError(
            "Unknown key(s) in the 'bridge' section: "
            + ", ".join(sorted(unknown))
            + f". Allowed keys: {', '.join(sorted(_ALLOWED_BRIDGE_KEYS))}"
        )
    if "pin" not in bridge:
        raise ConfigError("The 'bridge' section must define a 'pin'")
    _validate_pin(bridge["pin"])

    port = bridge.get("port", 51826)
    if isinstance(port, bool):
        raise ConfigError(f"bridge.port must be an integer (got {port!r})")
    if isinstance(port, str):
        if not (port.isascii() and port.isdigit()):
            raise ConfigError(
                f"bridge.port must be an integer between 1 and 65535 (got {port!r})"
            )
        port = int(port)
    if not isinstance(port, int) or not (1 <= port <= 65535):
        raise ConfigError(
            f"bridge.port must be an integer between 1 and 65535 (got {port!r})"
        )
    bridge["port"] = port

    name = bridge.get("name", "PyBridge")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("bridge.name must be a non-empty string")
    bridge["name"] = name

    persist = bridge.get("persist_file", "data/accessory.state")
    if not isinstance(persist, str) or not persist.strip():
        raise ConfigError("bridge.persist_file must be a non-empty string path")
    bridge["persist_file"] = persist


def _validate_platforms(platforms: Any) -> None:
    if not isinstance(platforms, list):
        raise ConfigError("'platforms' must be a list")
    for index, entry in enumerate(platforms):
        if not isinstance(entry, dict):
            raise ConfigError(
                f"platforms[{index}] must be a mapping (got {type(entry).__name__})"
            )
        name = entry.get("platform")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(
                f"platforms[{index}] must define a non-empty 'platform' string"
            )


def load_config(path: str) -> dict[str, Any]:
    """Load, expand and validate the YAML configuration file."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"Configuration file not found: {path}")

    try:
        with open(path, encoding="utf-8") as handle:
            raw = yaml.load(handle, _StrictSafeLoader)
    except OSError as exc:
        raise ConfigError(f"Could not read configuration file '{path}': {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(
            f"Invalid YAML in configuration file '{path}': {exc}"
        ) from exc

    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("The configuration root must be a mapping")

    unknown = set(raw) - _ALLOWED_ROOT_KEYS
    if unknown:
        raise ConfigError(
            "Unknown top-level key(s): "
            + ", ".join(sorted(unknown))
            + f". Allowed keys: {', '.join(sorted(_ALLOWED_ROOT_KEYS))}"
        )

    config = cast("dict[str, Any]", _expand_env(raw))

    _validate_bridge(config.get("bridge"))

    config.setdefault("platforms", [])
    _validate_platforms(config["platforms"])

    return config
