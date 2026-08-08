# -*- coding: utf-8 -*-
"""Test that /model (and /skills) get registered by register_slash_commands.

Verifies the fixed import path (qwenpaw.runtime.commands.*) surfaces the
control commands that the old qwenpaw.app.runner.* path silently dropped.
"""
import asyncio
import sys
import types
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]

# Plugin dir has a hyphen; load as a synthetic package.
_pkg = types.ModuleType("better_discord")
_pkg.__path__ = [str(PLUGIN_DIR)]
sys.modules["better_discord"] = _pkg

from better_discord.slash import SlashMixin  # noqa: E402


class FakeTree:
    """Minimal stand-in for discord.app_commands.CommandTree."""

    def __init__(self):
        self.commands = {}

    def clear_commands(self, guild=None):
        self.commands = {}

    def command(self, name, description):
        def deco(fn):
            self.commands[name] = (description, fn)
            return fn
        return deco


class FakeInteraction:
    def __init__(self):
        self.user = "tester"
        self.id = "itx-1"
        self.channel_id = "ch-1"
        self.guild_id = "guild-1"
        self.response = FakeResponse()


class FakeResponse:
    async def defer(self, **kwargs):
        pass


class FakeChannel:
    """Minimal BetterDiscordChannel-shaped object holding SlashMixin state."""

    channel = "better_discord"
    _pending_slash = {}
    _slash_started = {}
    _enqueue = None


def _collect():
    """Run register_slash_commands against a fake tree; return (seen, tree)."""
    fake = FakeChannel()
    fake._cmd_tree = FakeTree()
    fake._dispatch_slash = lambda interaction, text: None  # noqa: E731

    mixin = SlashMixin()
    mixin.__dict__.update(fake.__dict__)
    # register_slash_commands is a method on the mixin; bind it manually.
    async def run():
        await SlashMixin.register_slash_commands(mixin)
    asyncio.run(run())
    return mixin._cmd_tree.commands


def main():
    cmds = _collect()
    names = set(cmds.keys())
    print("Registered (%d): %s" % (len(names), sorted(names)))

    # Control commands that the old import path dropped.
    assert "model" in names, "FAIL: /model not registered"
    assert "skills" in names, "FAIL: /skills not registered"
    assert "stop" in names, "FAIL: /stop not registered"
    assert "approve" in names, "FAIL: /approve not registered"

    # Daemon commands (also dropped by the old import path).
    assert "status" in names, "FAIL: /status not registered"
    assert "restart" in names, "FAIL: /restart not registered"
    assert "logs" in names, "FAIL: /logs not registered"
    assert "version" in names, "FAIL: /version not registered"

    # Conversation commands must still be present.
    for conv in ("new", "clear", "history", "compact"):
        assert conv in names, "FAIL: /%s not registered" % conv

    # /model dispatch: registered as the interactive panel handler.
    handler = cmds["model"][1]
    assert handler.__name__ == "_cmd_model_panel", (
        "FAIL: handler name %s" % handler.__name__
    )
    print("ALL PASS: /model, /skills, control & daemon commands registered")


if __name__ == "__main__":
    main()
