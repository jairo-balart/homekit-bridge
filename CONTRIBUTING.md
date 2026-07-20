# Contributing to homekit-bridge

Thanks for your interest in improving homekit-bridge! This document describes
how to set up a development environment and the standards changes are expected
to meet.

## Development setup

```bash
git clone https://github.com/jairo-balart/homekit-bridge
cd homekit-bridge

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Quality gates

Every change must pass the same checks CI runs. Please run them locally before
opening a pull request:

```bash
ruff check .                        # lint
black --check .                     # formatting (run `black .` to fix)
mypy hbridge                        # static type checking
pytest                              # unit tests
```

- Keep the code **fully typed**; `mypy` must pass with no errors.
- Add or update **tests** for any behavior change. Prefer the fakes in
  `tests/conftest.py` over real network access — tests must not touch the
  Visonic cloud.
- Follow the existing style; formatting is enforced by `black` and import order
  by `ruff`.

## Adding a platform plugin

See the "Adding your own plugins" section of the [README](README.md). New
built-in plugins go in `hbridge/plugins/` and are auto-discovered; external
plugins can register via the `hbridge.platforms` entry-point group.

## Commit and PR guidelines

- Write focused commits with clear messages.
- Describe the motivation and testing performed in the pull request.
- Never commit secrets, real credentials, `config.yaml`, `.env`, or pairing
  state (`*.state`, `data/`). These are git-ignored on purpose.

## Reporting security issues

Please do **not** open public issues for security problems. See
[SECURITY.md](SECURITY.md) for how to report them responsibly.
