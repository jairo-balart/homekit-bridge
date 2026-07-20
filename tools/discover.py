#!/usr/bin/env python3
"""Discover your Visonic panel details (serial, model, state).

It needs the hostname, an ``app_id`` (UUID) and your Visonic-GO app credentials
(email + password). With those it lists the panels associated with your account
and shows the SERIAL of each one (the ``panel_serial`` config value).

If you also pass ``--user-code`` (your master code) and ``--panel-serial``, it
connects to the panel and shows detailed information and the current state.

Secrets
-------
Prefer environment variables (``VISONIC_EMAIL``, ``VISONIC_PASSWORD``,
``VISONIC_USER_CODE``). If a password or user code is required and not supplied
via an environment variable, you will be prompted securely (``getpass``).
Passing secrets as command-line flags is discouraged because they leak into
shell history and process listings; a warning is printed if you do so.

Examples
--------
  # List panels (discover the serial):
  python tools/discover.py --email you@email.com --app-id <uuid>

  # Show detail and state of a specific panel (you are prompted for the master
  # code, or set VISONIC_USER_CODE, so it never leaks into shell history):
  python tools/discover.py --email you@email.com --app-id <uuid> \
      --panel-serial 1A2B3C
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import sys
import time
import uuid

from requests import RequestException
from visonic import alarm as visonic_alarm
from visonic.exceptions import Error as VisonicError

# Default hostname for the official Visonic-GO app (self-monitoring).
DEFAULT_HOSTNAME = "visonic.tycomonitor.com"


def _from_env(cli_value, env_name):
    return cli_value if cli_value is not None else os.environ.get(env_name)


def _resolve_secret(cli_value, env_name, prompt, *, required):
    """Resolve a secret from CLI (discouraged), environment, or a secure prompt.

    A blank or whitespace-only CLI/environment value is treated as *absent* rather
    than a real secret: the library rejects such values as required-field errors,
    and (for the optional user code) an empty string would silently skip the
    requested panel-detail step and exit successfully. Falling through to the
    prompt (or ``None`` when optional) prevents both surprises.
    """
    if cli_value is not None and cli_value.strip():
        print(
            f"[!] Passing a secret via the command line ({prompt}) is insecure; "
            "prefer the environment variable "
            f"{env_name} or the interactive prompt.",
            file=sys.stderr,
        )
        return cli_value
    env_value = os.environ.get(env_name)
    if env_value is not None and env_value.strip():
        return env_value
    if required:
        return getpass.getpass(f"{prompt}: ")
    return None


def _wait_until_connected(alarm, attempts=10, delay=2.0) -> bool:
    for attempt in range(attempts):
        try:
            if alarm.connected() is True:
                return True
        except (VisonicError, RequestException):
            pass
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Discover Visonic panel details")
    parser.add_argument(
        "--hostname",
        default=os.environ.get("VISONIC_HOSTNAME", DEFAULT_HOSTNAME),
    )
    parser.add_argument(
        "--app-id", default=None, help="App UUID (one is generated if missing)"
    )
    parser.add_argument("--email", default=None)
    parser.add_argument(
        "--password",
        default=None,
        help="Discouraged; prefer VISONIC_PASSWORD or the secure prompt",
    )
    parser.add_argument("--panel-serial", default=None)
    parser.add_argument(
        "--user-code",
        default=None,
        help="Master code (discouraged on CLI; prefer VISONIC_USER_CODE)",
    )
    parser.add_argument(
        "--rest-version", default=None, help="Force REST version (default: auto)"
    )
    args = parser.parse_args(argv)

    email = _from_env(args.email, "VISONIC_EMAIL")
    app_id = _from_env(args.app_id, "VISONIC_APP_ID")
    panel_serial = _from_env(args.panel_serial, "VISONIC_PANEL_SERIAL")
    if panel_serial is not None and not panel_serial.strip():
        # A blank/whitespace panel serial is not a real value; treat it as absent
        # so it neither forces the (otherwise optional) user-code prompt nor is
        # passed verbatim to panel_login, mirroring the secret handling below.
        panel_serial = None

    if not email or not email.strip():
        parser.error("Missing --email (or VISONIC_EMAIL)")

    password = _resolve_secret(
        args.password, "VISONIC_PASSWORD", "Visonic password", required=True
    )

    # The user code is only needed for detail/state of a specific panel.
    user_code = _resolve_secret(
        args.user_code,
        "VISONIC_USER_CODE",
        "Panel master code",
        required=bool(panel_serial),
    )

    if not app_id:
        app_id = str(uuid.uuid4())
        print(f"[i] No --app-id provided; generating a new one: {app_id}")
        print("    Save it and reuse it in config.yaml (app_id).")
    else:
        try:
            app_uuid = uuid.UUID(str(app_id))
        except ValueError:
            parser.error(f"--app-id must be a valid UUID (got {app_id!r})")
        if app_uuid.int == 0:
            # The plugin rejects the nil UUID as a per-installation id, so refuse
            # it here too instead of telling the user to save an unusable value.
            parser.error(
                "--app-id must be a unique per-installation UUID, not the nil UUID"
            )
        # Canonicalize to the same textual form the plugin stores (``str(UUID)``),
        # so a braced/uppercase/unhyphenated input discovers under the exact app_id
        # the runtime will later present to the cloud.
        app_id = str(app_uuid)

    print(f"[i] Connecting to {args.hostname} ...")
    alarm = None
    try:
        # ``Setup.__init__`` fetches the panel's supported REST versions from the
        # server and selects one, so passing ``api_version`` folds an explicit
        # ``--rest-version`` into that same round-trip -- no separate
        # ``set_rest_version`` call is needed afterwards.
        alarm = visonic_alarm.Setup(
            args.hostname,
            app_id,
            api_version=str(args.rest_version) if args.rest_version else "latest",
        )

        try:
            versions = alarm.get_rest_versions()
            print(f"[i] Supported REST versions: {', '.join(versions)}")
        except Exception as exc:
            print(f"[i] Could not query REST versions ({type(exc).__name__}).")

        if not alarm.authenticate(email, password):
            print(
                "\n[!] Authentication was rejected (check email/password).",
                file=sys.stderr,
            )
            return 2
        print("[ok] Authentication successful.\n")

        panels = alarm.get_panels()
        if not panels:
            print("[!] No panels associated with this account.")
            print("    Associate one first from the app, or use alarm.panel_add().")
            return 1

        print("Panels associated with your account:")
        print("-" * 50)
        for panel in panels:
            print(f"  alias        : {panel.alias}")
            print(
                f"  panel_serial : {panel.panel_serial}   "
                "<-- use this in config.yaml"
            )
            print("-" * 50)

        if panel_serial and user_code:
            print(f"\n[i] Connecting to panel {panel_serial} for detail/state ...")
            if not alarm.panel_login(panel_serial, user_code):
                print(
                    "[!] Panel login was rejected (check panel serial/master code).",
                    file=sys.stderr,
                )
                return 2

            info = alarm.get_panel_info()
            print("\nPanel information:")
            print(f"  Manufacturer : {info.manufacturer}")
            print(f"  Model        : {info.model}")
            print(f"  Serial       : {info.serial}")
            print(f"  User         : {info.current_user}")

            print("\n[i] Waiting for the server to connect to the panel ...")
            if _wait_until_connected(alarm):
                status = alarm.get_status()
                print("\nCurrent state:")
                for part in status.partitions:
                    print(
                        f"  Partition {part.id}: state='{part.state}' "
                        f"status='{part.status}' ready={part.ready}"
                    )
            else:
                print(
                    "\n[!] The server did not connect to the panel in time; "
                    "retry in a few seconds."
                )
        elif panel_serial or user_code:
            print(
                "\n[i] To view detail/state provide BOTH the panel serial and "
                "the master code."
            )

        print("\n[ok] Done. Copy the 'panel_serial' into config.yaml.")
        return 0

    except VisonicError as exc:
        print(f"\n[VISONIC ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"\n[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        # The library keeps a persistent requests.Session with no public close();
        # release its pooled sockets before the process exits. Reaching the
        # name-mangled attribute mirrors the plugin's _close_session. If Setup
        # construction raised, ``alarm`` stays None and any partial session is left
        # to the OS to reclaim at process exit (this is a short-lived CLI, not the
        # long-lived worker that uses the __new__/__init__ split to close it).
        if alarm is not None:
            with contextlib.suppress(Exception):
                session = getattr(alarm.api, "_API__session", None)
                if session is not None:
                    session.close()


if __name__ == "__main__":
    sys.exit(main())
