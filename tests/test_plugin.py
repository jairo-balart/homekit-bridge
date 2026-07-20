from __future__ import annotations

import pytest
from hbridge import plugin
from hbridge.plugin import (
    Platform,
    get_platform,
    register_platform,
    registered_platforms,
)


@pytest.fixture
def clean_registry():
    original = dict(plugin._PLATFORMS)
    yield
    plugin._PLATFORMS.clear()
    plugin._PLATFORMS.update(original)


def test_register_and_get(clean_registry):
    @register_platform("unit_test_plat")
    class MyPlat(Platform):
        def accessories(self):
            return []

    assert get_platform("unit_test_plat") is MyPlat
    assert MyPlat.platform_name == "unit_test_plat"
    assert "unit_test_plat" in registered_platforms()


def test_duplicate_registration_rejected(clean_registry):
    @register_platform("dup_plat")
    class A(Platform):
        def accessories(self):
            return []

    with pytest.raises(ValueError):

        @register_platform("dup_plat")
        class B(Platform):
            def accessories(self):
                return []


def test_unknown_platform_raises():
    with pytest.raises(KeyError):
        get_platform("definitely_not_a_platform")


def test_base_accessories_not_implemented():
    with pytest.raises(NotImplementedError):
        Platform(None, {}, None).accessories()


def test_visonic_auto_discovered():
    import hbridge.bridge  # noqa: F401 - triggers plugin discovery

    assert "visonic_alarm" in registered_platforms()


def test_failed_plugin_does_not_leave_platform_registered(monkeypatch, clean_registry):
    # A plugin that registers a platform (via the @register_platform import side
    # effect) and *then* fails to finish importing must not leave a
    # half-initialised platform class in the registry.
    from importlib import metadata

    before = registered_platforms()

    class _HalfRegisteringEntryPoint:
        name = "half_baked"

        def load(self):
            register_platform("half_baked_plat")(type("P", (Platform,), {}))
            raise RuntimeError("import failed after registering")

    monkeypatch.setattr(
        metadata, "entry_points", lambda group: [_HalfRegisteringEntryPoint()]
    )
    plugin.load_entry_point_platforms()  # must not raise
    assert "half_baked_plat" not in registered_platforms()
    assert registered_platforms() == before


def test_broken_entry_point_plugin_is_isolated(monkeypatch, caplog):
    # A broken external plugin must never abort bridge startup -- including one
    # whose module calls sys.exit() at import time (raising SystemExit, which is
    # a BaseException, not an Exception).
    from importlib import metadata

    class _RaisingEntryPoint:
        name = "broken_plugin"

        def load(self):
            raise SystemExit("plugin aborted during import")

    monkeypatch.setattr(metadata, "entry_points", lambda group: [_RaisingEntryPoint()])
    with caplog.at_level("ERROR"):
        plugin.load_entry_point_platforms()  # must not raise
    assert "broken_plugin" in caplog.text
