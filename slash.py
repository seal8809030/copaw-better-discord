# -*- coding: utf-8 -*-
"""Slash-command mixin: dynamic registration of QwenPaw commands on Discord."""
from __future__ import annotations

import logging
import time
from typing import Any

import discord
from qwenpaw.schemas import ContentType, TextContent

logger = logging.getLogger("qwenpaw.better_discord")


class SlashMixin:
    """Registers QwenPaw's daemon / control / conversation commands as Discord
    slash commands and routes invocations back into the bot queue."""

    async def register_slash_commands(self) -> None:
        tree = self._cmd_tree
        tree.clear_commands(guild=None)
        seen: set[str] = set()

        def _handler(cmd_name: str):
            async def h(interaction: discord.Interaction, args: str = "") -> None:
                text = f"/{cmd_name} {args}".strip() if args else f"/{cmd_name}"
                await self._dispatch_slash(interaction, text)
            h.__name__ = f"_cmd_{cmd_name.replace('-', '_')}"
            return h

        def _register(name: str, description: str) -> None:
            if name in seen:
                return
            seen.add(name)
            tree.command(name=name, description=description)(_handler(name))

        # 1. Daemon commands
        try:
            from qwenpaw.runtime.commands.daemon import DAEMON_SHORT_ALIASES
            for _alias, sub in DAEMON_SHORT_ALIASES.items():
                if sub == "logs":
                    if sub in seen:
                        continue
                    seen.add(sub)

                    async def _logs(interaction: discord.Interaction, args: str = "") -> None:
                        # a bit more flexible with lines
                        await self._dispatch_slash(interaction, f"/logs {args}")
                    tree.command(name="logs", description="Tail recent log lines")(_logs)
                else:
                    _register(sub, f"Execute /{sub}")
        except Exception as e:
            logger.warning("Daemon slash commands: %s", e)

        # 2. Control commands (dynamic registry)
        try:
            from qwenpaw.runtime.commands.control import _COMMAND_REGISTRY
            for raw_name in _COMMAND_REGISTRY:
                name = raw_name.lstrip("/")
                if name == "model":
                    # /model opens the interactive panel; with args it keeps
                    # the official text subcommands (list/reset/info/switch).
                    if name in seen:
                        continue
                    seen.add(name)

                    async def _model_cmd(
                        interaction: discord.Interaction,
                        args: str = "",
                    ) -> None:
                        if args.strip():
                            await self._dispatch_slash(
                                interaction,
                                f"/model {args}",
                            )
                        else:
                            await self.open_model_panel(interaction)
                    _model_cmd.__name__ = "_cmd_model_panel"
                    tree.command(
                        name="model",
                        description="Show or switch AI model (interactive panel)",
                    )(_model_cmd)
                    continue
                if name == "approval":
                    # /approval opens the interactive approval panel; with
                    # args it keeps the official text subcommands
                    # (approve/deny/list/cancel).
                    if name in seen:
                        continue
                    seen.add(name)

                    async def _approval_cmd(
                        interaction: discord.Interaction,
                        args: str = "",
                    ) -> None:
                        if args.strip():
                            await self._dispatch_slash(
                                interaction,
                                f"/approval {args}",
                            )
                        else:
                            await self.open_approval_panel(interaction)
                    _approval_cmd.__name__ = "_cmd_approval_panel"
                    tree.command(
                        name="approval",
                        description="Manage tool approvals (interactive panel)",
                    )(_approval_cmd)
                    continue
                _register(name, f"Execute /{name}")
        except Exception as e:
            logger.warning("Control slash commands: %s", e)

        # 3. Conversation commands
        try:
            from qwenpaw.agents.command_handler import CommandHandler
            for cmd in sorted(CommandHandler.SYSTEM_COMMANDS):
                if cmd not in seen:
                    seen.add(cmd)
                    tree.command(name=cmd, description=f"Execute /{cmd}")(_handler(cmd))
        except Exception as e:
            logger.warning("Conversation slash commands: %s", e)

        logger.info("Slash commands registered (%d): %s", len(seen), sorted(seen))

    async def _dispatch_slash(self, interaction: discord.Interaction, cmd_text: str) -> None:
        try:
            await interaction.response.defer(ephemeral=False, thinking=True)
        except Exception:
            pass

        native = {
            "channel_id": self.channel,
            "sender_id": str(interaction.user),
            "content_parts": [TextContent(type=ContentType.TEXT, text=cmd_text)],
            "meta": {
                "user_id": str(interaction.user.id),
                "channel_id": str(interaction.channel_id),
                "guild_id": str(interaction.guild_id) if interaction.guild_id else None,
                "message_id": str(interaction.id),
                "is_dm": interaction.guild_id is None,
                "is_group": interaction.guild_id is not None,
                # Mark slash invocations so downstream transforms (e.g. the
                # sender prefix in build_agent_request_from_native) leave the
                # command text untouched — CommandHandler matches exact
                # "/cmd" text and would miss a prefixed variant.
                "is_slash": True,
            },
        }

        if self._enqueue:
            cid = native["meta"]["channel_id"]
            self._pending_slash[cid] = interaction
            self._slash_started[cid] = time.time()
            self._enqueue(native)
        else:
            logger.warning("Slash cmd _enqueue not ready")
            try:
                await interaction.edit_original_response(content="Bot queue not ready, try again shortly.")
            except Exception:
                pass

    # Internal state referenced by the mixin; initialized in channel.py.
    _cmd_tree: Any
    _pending_slash: dict[str, Any]
    _slash_started: dict[str, float]
    _enqueue: Any
