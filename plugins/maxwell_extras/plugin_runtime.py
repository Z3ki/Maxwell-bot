"""Compatibility entry point for plugins that installed the old runtime guards.

PluginManager now owns event and job timeouts, health counters and task
cancellation. Replacing its methods would bypass its event tracking on reload.
"""

from typing import Any


def install_plugin_runtime_guards(bot: Any) -> None:
    manager = getattr(bot, "plugin_manager", None)
    if manager is not None:
        manager._maxwell_runtime_guards_installed = True


__all__ = ["install_plugin_runtime_guards"]
