# -*- coding: utf-8 -*-
"""QwenPaw Connect WorkBuddy plugin entry point."""

try:  # loaded as a package by the plugin loader
    from .workbuddy.plugin_impl import WorkBuddyPlugin
except ImportError:  # loaded as a flat module
    from workbuddy.plugin_impl import WorkBuddyPlugin

plugin = WorkBuddyPlugin()
