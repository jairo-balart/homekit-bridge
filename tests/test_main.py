from __future__ import annotations

import errno
from types import SimpleNamespace

import pytest
from hbridge import _compat

_compat.apply()

from hbridge import __main__ as cli  # noqa: E402
from hbridge import __version__  # noqa: E402
from hbridge.config import ConfigError  # noqa: E402


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_gen_pin_flag_prints_valid_pin(capsys):
    from hbridge.config import _validate_pin

    assert cli.main(["--gen-pin"]) == 0
    pin = capsys.readouterr().out.strip()
    _validate_pin(pin)  # raises ConfigError if the generated PIN is invalid


def test_config_error_returns_2(monkeypatch):
    def boom(_path):
        raise ConfigError("bad config")

    monkeypatch.setattr(cli, "load_config", boom)
    assert cli.main(["missing.yaml"]) == 2


def test_missing_file_returns_2(monkeypatch):
    def boom(_path):
        raise FileNotFoundError("nope")

    monkeypatch.setattr(cli, "load_config", boom)
    assert cli.main(["missing.yaml"]) == 2


def test_build_error_returns_2(monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})

    def boom(_cfg):
        raise ConfigError("bad bridge")

    monkeypatch.setattr(cli, "build_driver", boom)
    assert cli.main(["config.yaml"]) == 2


def test_unexpected_build_error_returns_2(monkeypatch):
    # An unexpected (non-config) plugin/build failure is deterministic and
    # unrecoverable, so main() must classify it as exit 2 (not let it escape as an
    # exit-1 traceback), matching the systemd RestartPreventExitStatus=2 contract.
    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})

    def boom(_cfg):
        raise RuntimeError("a plugin blew up while constructing accessories")

    monkeypatch.setattr(cli, "build_driver", boom)
    assert cli.main(["config.yaml"]) == 2


def test_network_build_error_returns_1(monkeypatch):
    # Building the driver does one piece of environment-dependent network I/O:
    # HAP-python resolves the local address via a UDP route lookup. A transient
    # routing OSError (network unreachable while the interface comes up) can clear
    # on a restart, so main() must exit 1 (restartable) -- not 2 -- so systemd's
    # RestartPreventExitStatus=2 does not permanently give up.
    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})

    def boom(_cfg):
        raise OSError(errno.ENETUNREACH, "Network is unreachable")

    monkeypatch.setattr(cli, "build_driver", boom)
    assert cli.main(["config.yaml"]) == 1


def test_deterministic_os_error_returns_2(monkeypatch):
    # A non-transient OSError (e.g. EACCES from a plugin touching a protected
    # path) is deterministic: a restart will only reproduce it, so main() must
    # exit 2 (permanent) rather than looping forever under systemd.
    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})

    def boom(_cfg):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(cli, "build_driver", boom)
    assert cli.main(["config.yaml"]) == 2


def test_systemexit_build_error_returns_2(monkeypatch):
    # A plugin calling sys.exit during setup raises SystemExit (a BaseException,
    # not caught by ``except Exception``). Left to propagate it would exit the
    # process with the plugin's own status (possibly 0), reporting a failed build
    # as SUCCESS. main() must intercept it and exit 2.
    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})

    def boom(_cfg):
        raise SystemExit(0)

    monkeypatch.setattr(cli, "build_driver", boom)
    assert cli.main(["config.yaml"]) == 2


def test_successful_run(monkeypatch):
    events = []
    closed = []

    class FakeDriver:
        loop = SimpleNamespace(close=lambda: closed.append(True))

    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})
    monkeypatch.setattr(cli, "build_driver", lambda _c: FakeDriver())
    monkeypatch.setattr(cli.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(cli, "_run_driver", lambda _d: events.append("run"))

    torn = []
    monkeypatch.setattr(cli, "teardown_platforms", lambda d: torn.append(d))

    assert cli.main(["config.yaml"]) == 0
    assert "run" in events
    assert len(torn) == 1
    assert closed == [True]  # the loop is closed after teardown


def test_teardown_runs_even_if_run_raises(monkeypatch):
    class FakeDriver:
        loop = SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})
    monkeypatch.setattr(cli, "build_driver", lambda _c: FakeDriver())
    monkeypatch.setattr(cli.signal, "signal", lambda *_a: None)

    def boom(_d):
        raise RuntimeError("crash")

    monkeypatch.setattr(cli, "_run_driver", boom)

    torn = []
    monkeypatch.setattr(cli, "teardown_platforms", lambda d: torn.append(d))

    with pytest.raises(RuntimeError, match="crash"):
        cli.main(["config.yaml"])
    assert len(torn) == 1


def test_startup_failure_returns_nonzero(monkeypatch):
    class FakeDriver:
        loop = SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(cli, "load_config", lambda _p: {"bridge": {}})
    monkeypatch.setattr(cli, "build_driver", lambda _c: FakeDriver())
    monkeypatch.setattr(cli.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(cli, "_run_driver", lambda _d: OSError("port in use"))

    torn = []
    monkeypatch.setattr(cli, "teardown_platforms", lambda d: torn.append(d))

    assert cli.main(["config.yaml"]) == 1
    assert len(torn) == 1


def test_close_hap_server_closes_listening_socket():
    closed = []
    server = SimpleNamespace(close=lambda: closed.append(True))
    driver = SimpleNamespace(http_server=SimpleNamespace(server=server))
    cli._close_hap_server(driver)
    assert closed == [True]


def test_close_hap_server_is_noop_when_server_absent():
    # A driver whose HAP server never opened (startup failed early) or a stub
    # without one must be tolerated without raising.
    cli._close_hap_server(SimpleNamespace())
    cli._close_hap_server(SimpleNamespace(http_server=SimpleNamespace(server=None)))


def test_run_driver_returns_none_on_clean_run():
    import asyncio

    class _FakeDriver:
        def __init__(self):
            self.loop = asyncio.new_event_loop()

        async def async_start(self):
            # A healthy server keeps running until something stops the loop.
            self.loop.call_soon(self.loop.stop)

    driver = _FakeDriver()
    try:
        assert cli._run_driver(driver) is None
    finally:
        driver.loop.close()


def test_run_driver_surfaces_startup_failure():
    import asyncio

    class _FakeDriver:
        def __init__(self):
            self.loop = asyncio.new_event_loop()

        async def async_start(self):
            raise OSError("address already in use")

    driver = _FakeDriver()
    try:
        err = cli._run_driver(driver)
    finally:
        driver.loop.close()
    assert isinstance(err, OSError)


def test_supervised_stop_halts_loop_even_if_async_stop_raises():
    import asyncio

    class _FakeDriver:
        def __init__(self):
            self.loop = asyncio.new_event_loop()

        async def async_stop(self):
            raise RuntimeError("mDNS cleanup failed")

    driver = _FakeDriver()
    loop = driver.loop
    # Schedule the supervised stop and run the loop; it must stop despite the
    # cleanup error, instead of spinning forever.
    loop.call_soon(loop.create_task, cli._supervised_stop(driver))
    loop.run_forever()
    loop.close()
    assert not loop.is_running()


def test_signal_handler_is_idempotent(monkeypatch):
    # A second SIGINT/SIGTERM must not schedule a second concurrent
    # _supervised_stop: async_stop tears down the driver with no reentrancy guard.
    handlers = {}
    monkeypatch.setattr(
        cli.signal,
        "signal",
        lambda signum, handler: handlers.__setitem__(signum, handler),
    )

    scheduled = []

    class _FakeLoop:
        def call_soon_threadsafe(self, callback, *args):
            scheduled.append((callback, args))

        def create_task(self, coro):
            coro.close()  # avoid an un-awaited-coroutine warning in the test
            return coro

    driver = SimpleNamespace(loop=_FakeLoop())
    cli._install_signal_handlers(driver)

    handler = handlers[cli.signal.SIGINT]
    handler(cli.signal.SIGINT, None)
    handler(cli.signal.SIGTERM, None)  # a second signal must be ignored

    assert len(scheduled) == 1
    # Close the un-awaited _supervised_stop coroutine the first signal created.
    for _callback, args in scheduled:
        for arg in args:
            if hasattr(arg, "close"):
                arg.close()
