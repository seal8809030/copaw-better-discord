# -*- coding: utf-8 -*-
"""Better Discord plugin entry point.

Registers :class:`BetterDiscordChannel` (an enhanced Discord channel
with embed cards, lazy thinking threads, typing indicators, LLM-based
thread renaming, table -> image rendering, and dynamic slash commands)
with the QwenPaw plugin system.
"""
from __future__ import annotations

import logging

from .better_discord import BetterDiscordChannel

logger = logging.getLogger("qwenpaw.plugin.better_discord")


class BetterDiscordPlugin:
    """Plugin object exported as ``plugin`` (required by PluginLoader)."""

    def register(self, api) -> None:
        """Register the BetterDiscord channel with the plugin API."""
        api.register_channel(
            channel_class=BetterDiscordChannel,
            label="Better Discord",
            description=(
                "Enhanced Discord channel: embed cards, lazy thinking "
                "threads, typing indicators, LLM-based thread renaming, "
                "table -> image rendering, and dynamic slash commands."
            ),
            config_fields=[
                {
                    "name": "bot_token",
                    "label": "Bot Token",
                    "type": "password",
                    "required": True,
                    "placeholder": "MTE...",
                    "help": "Discord bot token from the Developer Portal.",
                },
                {
                    "name": "bot_prefix",
                    "label": "Bot Prefix",
                    "type": "text",
                    "required": False,
                    "placeholder": "",
                    "help": "Optional prefix for bot messages.",
                },
                {
                    "name": "http_proxy",
                    "label": "HTTP Proxy",
                    "type": "text",
                    "required": False,
                    "placeholder": "http://127.0.0.1:7890",
                    "help": "Optional HTTP proxy for Discord connections.",
                },
                {
                    "name": "http_proxy_auth",
                    "label": "HTTP Proxy Auth",
                    "type": "text",
                    "required": False,
                    "placeholder": "",
                    "help": "user:password for the HTTP proxy, if required.",
                },
            ],
        )
        logger.info("BetterDiscord plugin registered channel 'better_discord'")


plugin = BetterDiscordPlugin()
