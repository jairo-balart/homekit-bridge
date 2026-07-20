# Security Policy

## Reporting a vulnerability

Please report security vulnerabilities **privately**. Do not open a public
GitHub issue for security problems.

- Use GitHub's **private vulnerability reporting** ("Report a vulnerability" in
  the repository's *Security* tab), or
- Contact the maintainers directly through the address listed on the project
  page.

Please include enough detail to reproduce the issue (affected version, steps,
and impact). We aim to acknowledge reports promptly and will keep you informed
of remediation progress.

## Handling secrets

homekit-bridge talks to the Visonic cloud with your account credentials and
panel master code. To keep them safe:

- Store credentials in environment variables or a git-ignored `.env` file, not
  in `config.yaml`. The config supports `${VAR}` / `${VAR:-default}` expansion.
- Keep `.env` and any secrets file `chmod 600`, owned by whichever identity
  reads it: the process itself when run directly or via Docker/Compose (the
  invoking/service user), or `root` when systemd loads it through
  `EnvironmentFile=` (systemd reads it as root before dropping to `User=`, so a
  root-owned `600` file keeps it unreadable even to the service user).
- The HomeKit pairing state (`data/accessory.state`) contains the bridge's
  private keys. Treat `data/` as sensitive and never commit it.
- The bundled `docker-compose.yml` and `systemd` unit run the process
  unprivileged with a hardened sandbox (read-only root filesystem / dropped
  capabilities). Prefer them over ad-hoc `root` execution.

## Supported versions

This project is pre-1.0; security fixes are applied to the latest release on the
default branch.
