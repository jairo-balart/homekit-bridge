from __future__ import annotations

import os

import pytest
from hbridge import _compat

_compat.apply()

from hbridge import bridge as bridge_mod  # noqa: E402
from hbridge import plugin  # noqa: E402
from hbridge.config import ConfigError  # noqa: E402
from hbridge.plugin import Platform, register_platform  # noqa: E402


@pytest.fixture
def clean_registry():
    original = dict(plugin._PLATFORMS)
    yield
    plugin._PLATFORMS.clear()
    plugin._PLATFORMS.update(original)


def _base_cfg(tmp_path, platforms):
    return {
        "bridge": {
            "name": "PyBridge",
            "pin": "031-45-712",
            "port": 0,
            "persist_file": str(tmp_path / "data" / "accessory.state"),
        },
        "platforms": platforms,
    }


def test_build_driver_applies_compat_shim(tmp_path, monkeypatch, clean_registry):
    # ``build_driver`` is the public build API, so it must install the HAP-python
    # child-watcher compatibility shim (defence in depth for callers that later
    # ``start()`` the driver on an interpreter lacking the deprecated asyncio API),
    # not rely on the CLI entry point having done so.
    called = []
    monkeypatch.setattr(bridge_mod, "_compat_apply", lambda: called.append(True))
    cfg = _base_cfg(tmp_path, [])
    driver = bridge_mod.build_driver(cfg)
    try:
        assert called == [True]
    finally:
        bridge_mod.teardown_platforms(driver)
        driver.loop.close()


def test_persist_dir_created_and_teardown(tmp_path, clean_registry):
    torn_down = []

    @register_platform("dummy_ok")
    class DummyOk(Platform):
        def setup(self):
            self.did_setup = True

        def accessories(self):
            from pyhap.accessory import Accessory

            return [Accessory(self.driver, "Dummy")]

        def teardown(self):
            torn_down.append(self.platform_name)

    cfg = _base_cfg(tmp_path, [{"platform": "dummy_ok"}])
    driver = bridge_mod.build_driver(cfg)
    try:
        assert os.path.isdir(tmp_path / "data")
        assert len(driver.hbridge_platforms) == 1
    finally:
        bridge_mod.teardown_platforms(driver)
        driver.loop.close()
    assert torn_down == ["dummy_ok"]


def test_persist_dir_expands_user(tmp_path, monkeypatch, clean_registry):
    # A ``~`` in the persist path must be expanded the same way HAP-python does
    # (it runs the path through os.path.expanduser), or we would create the wrong
    # directory while it writes accessory state somewhere else entirely.
    monkeypatch.setenv("HOME", str(tmp_path))

    @register_platform("dummy_exp")
    class DummyExp(Platform):
        def accessories(self):
            return []

    cfg = _base_cfg(tmp_path, [{"platform": "dummy_exp"}])
    cfg["bridge"]["persist_file"] = "~/hbstate/accessory.state"
    driver = bridge_mod.build_driver(cfg)
    try:
        assert (tmp_path / "hbstate").is_dir()
    finally:
        bridge_mod.teardown_platforms(driver)
        driver.loop.close()


def test_add_accessory_oserror_is_config_error(tmp_path, monkeypatch, clean_registry):
    # ``AccessoryDriver.add_accessory`` persists (or loads) the state file, so an
    # OSError there must surface as a clean ConfigError, not an escaping traceback.
    from pyhap.accessory_driver import AccessoryDriver

    torn_down = []

    @register_platform("dummy_persist_fail")
    class DummyPersistFail(Platform):
        def accessories(self):
            return []

        def teardown(self):
            torn_down.append("dummy_persist_fail")

    def boom(self, accessory):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(AccessoryDriver, "add_accessory", boom)
    cfg = _base_cfg(tmp_path, [{"platform": "dummy_persist_fail"}])
    with pytest.raises(ConfigError, match="Cannot access the state file"):
        bridge_mod.build_driver(cfg)
    # The already-initialised platform must still be torn down on this path.
    assert torn_down == ["dummy_persist_fail"]


def test_corrupt_state_file_is_config_error(tmp_path, clean_registry):
    # A corrupt/schema-invalid persisted state file makes HAP-python raise while
    # decoding it (e.g. a JSON list -> TypeError); it must surface as a clean
    # ConfigError advising a restore rather than an opaque traceback.
    @register_platform("dummy_corrupt")
    class DummyCorrupt(Platform):
        def accessories(self):
            return []

    persist = tmp_path / "data" / "accessory.state"
    persist.parent.mkdir(parents=True)
    persist.write_text("[]")  # valid JSON but the wrong shape (list, not mapping)
    cfg = _base_cfg(tmp_path, [{"platform": "dummy_corrupt"}])
    cfg["bridge"]["persist_file"] = str(persist)
    with pytest.raises(ConfigError, match="corrupt or has an unexpected format"):
        bridge_mod.build_driver(cfg)


def test_state_file_with_wrong_field_shape_is_config_error(tmp_path, clean_registry):
    # A state file that is valid JSON with the mandatory keys but a field of the
    # wrong shape (``paired_clients`` as a list) makes HAP-python's decoder call
    # ``.items()`` on a list -> AttributeError; it too must surface as a clean
    # ConfigError, not an opaque traceback.
    @register_platform("dummy_attr")
    class DummyAttr(Platform):
        def accessories(self):
            return []

    persist = tmp_path / "data" / "accessory.state"
    persist.parent.mkdir(parents=True)
    persist.write_text(
        '{"mac":"AA:BB:CC:DD:EE:FF","config_version":1,'
        '"client_properties":{},"paired_clients":[]}'
    )
    cfg = _base_cfg(tmp_path, [{"platform": "dummy_attr"}])
    cfg["bridge"]["persist_file"] = str(persist)
    with pytest.raises(ConfigError, match="corrupt or has an unexpected format"):
        bridge_mod.build_driver(cfg)


def test_failure_rolls_back_and_tears_down(tmp_path, clean_registry):
    torn_down = []

    @register_platform("dummy_first")
    class DummyFirst(Platform):
        def accessories(self):
            from pyhap.accessory import Accessory

            return [Accessory(self.driver, "First")]

        def teardown(self):
            torn_down.append("dummy_first")

    @register_platform("dummy_bad")
    class DummyBad(Platform):
        def accessories(self):
            raise RuntimeError("boom")

    cfg = _base_cfg(tmp_path, [{"platform": "dummy_first"}, {"platform": "dummy_bad"}])
    with pytest.raises(RuntimeError):
        bridge_mod.build_driver(cfg)
    # The already-initialised platform must have been torn down.
    assert torn_down == ["dummy_first"]


def test_rollback_tears_down_on_baseexception_and_continues(tmp_path, clean_registry):
    # A plugin that raises a BaseException (e.g. SystemExit) during build must
    # still trigger rollback, and one platform's teardown failing (even with a
    # BaseException) must not abort the remaining teardowns.
    torn_down = []

    @register_platform("dummy_a")
    class DummyA(Platform):
        def accessories(self):
            from pyhap.accessory import Accessory

            return [Accessory(self.driver, "A")]

        def teardown(self):
            torn_down.append("dummy_a")

    @register_platform("dummy_b")
    class DummyB(Platform):
        def accessories(self):
            from pyhap.accessory import Accessory

            return [Accessory(self.driver, "B")]

        def teardown(self):
            torn_down.append("dummy_b")
            raise SystemExit("teardown aborted")

    @register_platform("dummy_exit")
    class DummyExit(Platform):
        def accessories(self):
            raise SystemExit("import aborted")

    cfg = _base_cfg(
        tmp_path,
        [
            {"platform": "dummy_a"},
            {"platform": "dummy_b"},
            {"platform": "dummy_exit"},
        ],
    )
    with pytest.raises(SystemExit, match="import aborted"):
        bridge_mod.build_driver(cfg)
    # Both earlier platforms are torn down (reverse order) even though dummy_b's
    # own teardown raised a BaseException.
    assert torn_down == ["dummy_b", "dummy_a"]


def test_unknown_platform_is_config_error(tmp_path, clean_registry):
    cfg = _base_cfg(tmp_path, [{"platform": "nope_not_real"}])
    with pytest.raises(ConfigError):
        bridge_mod.build_driver(cfg)


def test_unwritable_persist_dir_is_config_error(tmp_path, clean_registry):
    # An unwritable persist-state path must surface as a clean ConfigError (so
    # the CLI exits 2 with a helpful message) rather than an OSError traceback.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    cfg = _base_cfg(tmp_path, [{"platform": "dummy_ok"}])
    cfg["bridge"]["persist_file"] = str(blocker / "sub" / "accessory.state")
    with pytest.raises(ConfigError):
        bridge_mod.build_driver(cfg)


def test_setup_failure_still_tears_down(tmp_path, clean_registry):
    torn_down = []

    @register_platform("dummy_setup_fail")
    class DummySetupFail(Platform):
        def setup(self):
            raise RuntimeError("setup boom")

        def accessories(self):
            return []

        def teardown(self):
            torn_down.append("dummy_setup_fail")

    cfg = _base_cfg(tmp_path, [{"platform": "dummy_setup_fail"}])
    with pytest.raises(RuntimeError, match="setup boom"):
        bridge_mod.build_driver(cfg)
    # A platform that fails inside its own setup() must still be torn down.
    assert torn_down == ["dummy_setup_fail"]


def test_teardown_runs_in_reverse_order(tmp_path, clean_registry):
    order = []

    @register_platform("dummy_a")
    class DummyA(Platform):
        def accessories(self):
            return []

        def teardown(self):
            order.append("a")

    @register_platform("dummy_b")
    class DummyB(Platform):
        def accessories(self):
            return []

        def teardown(self):
            order.append("b")

    cfg = _base_cfg(tmp_path, [{"platform": "dummy_a"}, {"platform": "dummy_b"}])
    driver = bridge_mod.build_driver(cfg)
    bridge_mod.teardown_platforms(driver)
    driver.loop.close()
    assert order == ["b", "a"]


def test_driver_loop_closed_on_build_failure(tmp_path, clean_registry):
    @register_platform("dummy_explode")
    class DummyExplode(Platform):
        def accessories(self):
            raise RuntimeError("kaboom")

    captured = {}
    original = bridge_mod.AccessoryDriver

    class TrackingDriver(original):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured["driver"] = self

    bridge_mod.AccessoryDriver = TrackingDriver
    try:
        cfg = _base_cfg(tmp_path, [{"platform": "dummy_explode"}])
        with pytest.raises(RuntimeError, match="kaboom"):
            bridge_mod.build_driver(cfg)
    finally:
        bridge_mod.AccessoryDriver = original
    # The event loop of the never-started driver must be closed, not leaked.
    assert captured["driver"].loop.is_closed()


def test_validate_bridge_name_accepts_normal_name():
    # A plain name well within the mDNS budget passes unchanged.
    bridge_mod._validate_bridge_name("Living Room Bridge")


def test_validate_bridge_name_rejects_punctuation_only():
    # A name that sanitizes to empty (no letters/digits) cannot be advertised
    # over mDNS and would otherwise crash at runtime with exit 1; reject it up
    # front as a ConfigError (exit 2).
    with pytest.raises(ConfigError, match="empty mDNS name"):
        bridge_mod._validate_bridge_name("!!!")


def test_validate_bridge_name_rejects_too_long():
    # HAP-python never truncates the name; a sanitized name longer than the mDNS
    # label budget raises BadTypeInNameException at startup. Fail fast instead.
    with pytest.raises(ConfigError, match="too long"):
        bridge_mod._validate_bridge_name("B" * 57)


def test_validate_bridge_name_accepts_max_length():
    # 56 sanitized characters is the exact upper bound (63-byte label minus the
    # 6-char MAC suffix and its separating space) and must be accepted.
    bridge_mod._validate_bridge_name("B" * 56)


def test_build_driver_rejects_unadvertisable_bridge_name(tmp_path, clean_registry):
    cfg = _base_cfg(tmp_path, [])
    cfg["bridge"]["name"] = "@@@"
    with pytest.raises(ConfigError, match="empty mDNS name"):
        bridge_mod.build_driver(cfg)
