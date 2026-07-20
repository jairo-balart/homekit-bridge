# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-07-20

Initial public release: a Homebridge-style HomeKit bridge, written in Python on
top of HAP-python, that exposes a Visonic PowerMaster alarm (via the Visonic-GO /
BWA cloud API) to Apple HomeKit as a Security System accessory.

### Added
- HomeKit bridge built on HAP-python, driven by a simple YAML configuration with
  a plugin/platform architecture: built-in plugins are auto-discovered and
  external ones can be registered through the `hbridge.platforms` entry-point
  group.
- Visonic PowerMaster plugin exposing the alarm as a HomeKit Security System:
  arm home / arm away / night / disarm, live state polling, a configurable
  `night_arm` mapping, and single- or multi-partition panels.
- Robust cloud client: classified error handling with re-authentication,
  bounded retries with backoff, login-throttle cooldowns honoured before retry,
  and a `StatusFault` characteristic that reflects connectivity.
- Reliable command handling: confirmation via the Visonic process token, a
  pending-target guard so stale polls cannot revert a just-issued command, and
  deferral/replay of a command issued before the first successful poll.
- Strict, validated configuration: environment-variable substitution
  (`${VAR}` / `${VAR:-default}`), hostname validation and IDNA canonicalisation,
  HomeKit PIN format/quality enforcement, and a `--gen-pin` helper that prints a
  cryptographically-random, guaranteed-valid pairing PIN.
- `tools/discover.py` helper for discovering panel details from the cloud.
- Container `HEALTHCHECK` (`hbridge.healthcheck`) that verifies the HAP port and
  selects the socket family from the resolved bind address.
- Packaging via `pyproject.toml` (PEP 621) with a `hbridge` console script, a
  `[dev]` extra, a `py.typed` marker, and full type annotations passing `mypy`.
- Hardened Docker image and `docker-compose.yml`, and a hardened systemd unit for
  bare-metal deployment.
- Comprehensive, network-free `pytest` suite and GitHub Actions CI (lint, format
  check, strict type check, tests on Python 3.10–3.12, and a Docker build/smoke
  test), run against both range-resolved and hash-locked dependencies.
- Project documentation: `README.md`, `CONTRIBUTING.md`, `SECURITY.md`,
  `.env.example`, `config.example.yaml`, and `LICENSE` (MIT).
