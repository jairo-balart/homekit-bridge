"""Built-in platform plugins.

Every module in this package that is not private (does not start with ``_``) is
imported automatically so its ``@register_platform`` decorators run. This means
adding a new built-in plugin only requires dropping a module in this directory —
no edits to this file are necessary. External plugins shipped as separate
distributions are discovered through the ``hbridge.platforms`` entry-point group.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil

from ..plugin import load_entry_point_platforms

log = logging.getLogger("hbridge.plugins")

__all__ = ["load_entry_point_platforms"]


def _discover_builtin_plugins() -> None:
    for module_info in pkgutil.iter_modules(__path__):
        if module_info.name.startswith("_"):
            continue
        try:
            importlib.import_module(f"{__name__}.{module_info.name}")
        except Exception:
            # A built-in plugin is our own first-party code: a failure to import
            # it is a bug (missing dependency, syntax/typo) that must surface
            # loudly rather than silently shipping a bridge with a missing
            # accessory. External entry-point plugins are tolerated separately.
            log.exception("Failed to import built-in plugin '%s'", module_info.name)
            raise


# Built-in discovery is local and cheap, so it runs at import. Loading external
# entry-point plugins (which may execute third-party code) is deferred to
# ``build_driver`` so lightweight invocations like ``--version`` stay side-effect
# free and fast.
_discover_builtin_plugins()
