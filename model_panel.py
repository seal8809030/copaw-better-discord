# -*- coding: utf-8 -*-
"""Interactive model control panel for Discord.

Renders ``/model`` as an embed + select menu + action buttons, backed by
exactly the same APIs the framework's ``ModelCommandHandler`` uses:

  - ProviderManager.list_provider_info()  -> model list
  - workspace.config.active_model         -> current state (agent -> global)
  - save_agent_config() + ModelSlotConfig -> switch/reset persistence

Mapping to the official text command (1:1):
  select a model  -> /model <provider_id>:<model_id>
  reset button    -> /model reset
  info button     -> /model info <active model>
  panel embed     -> /model (show current)

Design constraints:
  - Discord Select menus cap at 25 options; when more models exist the
    panel splits into one select per provider.
  - No permission checks, matching the official control command behavior.
  - Component interactions are routed by custom_id prefix ``bd_model:``.
"""
from __future__ import annotations

import logging
from typing import Any

import discord

logger = logging.getLogger("qwenpaw.better_discord")

# Custom-id namespace for model-panel components.
PANEL_PREFIX = "bd_model:"
SELECT_ID = f"{PANEL_PREFIX}select"          # single select (<=25 models)
SELECT_PROVIDER_ID = f"{PANEL_PREFIX}select:"  # per-provider select prefix
RESET_ID = f"{PANEL_PREFIX}reset"
INFO_ID = f"{PANEL_PREFIX}info"
BACK_ID = f"{PANEL_PREFIX}back"

DISCORD_SELECT_MAX = 25
VIEW_MAX_ROWS = 5  # discord.ui.View allows at most 5 rows (one select each)

# Select-option emoji MUST be a single standard emoji without U+FE0F
# variation selectors: Discord rejects FE0F-combined or multi-emoji names
# in select options (400 Invalid Form Body). Multi-modal capability text
# stays in the option description, which is plain text and unrestricted.
EMOJI_IMAGE = "📷"
EMOJI_VIDEO = "🎥"
EMOJI_ACTIVE = "✅"

COLOR_MODEL = 0xEB459E


class ModelPanelMixin:
    """Interactive /model panel on top of BetterDiscordChannel."""

    # ── public entry: slash /model (no args) ─────────────────────────────
    async def open_model_panel(self, interaction: discord.Interaction) -> None:
        """Reply to a /model invocation with the interactive panel."""
        try:
            await self._send_model_panel(interaction, followup=False)
        except Exception:
            logger.exception("open_model_panel failed")
            await self._safe_respond_error(interaction)

    # ── public entry: component callback ─────────────────────────────────
    async def handle_model_component(self, interaction: discord.Interaction) -> bool:
        """Handle a model-panel component interaction.

        Returns True if the interaction belonged to the model panel.
        """
        data = interaction.data if isinstance(interaction.data, dict) else {}
        cid = str(data.get("custom_id", ""))
        if not cid.startswith(PANEL_PREFIX):
            return False
        try:
            await self._route_model_component(interaction, cid)
        except Exception:
            logger.exception("model panel component failed")
            await self._safe_respond_error(interaction)
        return True

    # ── routing ──────────────────────────────────────────────────────────
    async def _route_model_component(
        self,
        interaction: discord.Interaction,
        cid: str,
    ) -> None:
        if cid == SELECT_ID or cid.startswith(SELECT_PROVIDER_ID):
            data = interaction.data if isinstance(interaction.data, dict) else {}
            values = data.get("values") or []
            if values:
                await self._model_switch(interaction, str(values[0]))
        elif cid == RESET_ID:
            await self._model_reset(interaction)
        elif cid == INFO_ID:
            await self._model_info(interaction)
        elif cid == BACK_ID:
            await self._send_model_panel(interaction, followup=True)

    # ── panel rendering ──────────────────────────────────────────────────
    async def _send_model_panel(
        self,
        interaction: discord.Interaction,
        *,
        followup: bool,
    ) -> None:
        workspace = self._workspace
        if workspace is None:
            await self._send_text(
                interaction,
                followup,
                "Model panel unavailable (workspace not ready).",
            )
            return
        embed, view = await self._build_panel(workspace)
        if followup:
            await interaction.response.defer()
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view)

    async def _build_panel(
        self,
        workspace: Any,
    ) -> tuple[discord.Embed, discord.ui.View]:
        from qwenpaw.providers.provider_manager import ProviderManager

        manager = ProviderManager.get_instance()
        agent_config = workspace.config

        # Current state: agent-specific first, then global default.
        active = agent_config.active_model
        source = "agent-specific"
        if active is None or not active.provider_id:
            active = manager.get_active_model()
            source = "global default"

        infos = await self._list_configured_providers(manager)

        embed = discord.Embed(title="🤖 Model Control Panel", color=COLOR_MODEL)
        if active and active.provider_id:
            embed.add_field(
                name="Current Model",
                value=f"`{active.provider_id}:{active.model}` {EMOJI_ACTIVE}\n"
                f"*{source}*",
                inline=False,
            )
        else:
            embed.add_field(
                name="Current Model",
                value="*none configured — select one below*",
                inline=False,
            )
        total_models = sum(
            len(info.models) + len(info.extra_models) for info in infos
        )
        embed.add_field(name="Providers", value=str(len(infos)), inline=True)
        embed.add_field(name="Models", value=str(total_models), inline=True)
        embed.set_footer(text="Select a model to switch • up to 25 options per menu")

        view = await self._build_view(infos, active)
        return embed, view

    async def _list_configured_providers(self, manager: Any) -> list[Any]:
        """Providers that are usable: key configured (if required) and have
        at least one model. Mirrors the official ``/model list`` filter."""
        infos = await manager.list_provider_info()
        out = []
        for info in infos:
            if info.require_api_key and not info.api_key:
                continue
            if not (info.models or info.extra_models):
                continue
            out.append(info)
        return out

    async def _build_view(
        self,
        infos: list[Any],
        active: Any,
    ) -> discord.ui.View:
        active_key = None
        if active and active.provider_id:
            active_key = f"{active.provider_id}:{active.model}"

        options = []
        for info in infos:
            extra_ids = {m.id for m in info.extra_models}
            for model in info.models + info.extra_models:
                emoji = None
                if model.supports_image and model.supports_video:
                    emoji = EMOJI_VIDEO
                elif model.supports_image:
                    emoji = EMOJI_IMAGE
                elif model.supports_video:
                    emoji = EMOJI_VIDEO
                value = f"{info.id}:{model.id}"
                if len(value) > 100:
                    # Discord caps select option values at 100 chars; a
                    # truncated value would corrupt the provider:model spec.
                    logger.warning(
                        "model panel: skip option (value>100): %s", value
                    )
                    continue
                desc = info.name
                if model.id in extra_ids:
                    desc += " (user-added)"
                if value == active_key:
                    desc = f"{EMOJI_ACTIVE} {desc}"
                options.append(
                    discord.SelectOption(
                        label=str(model.id)[:100],
                        value=value,
                        description=desc[:100],
                        emoji=emoji,
                    ),
                )

        view = discord.ui.View(timeout=None)
        if not options:
            view.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.secondary,
                    label="No models available — configure in web console",
                    custom_id=RESET_ID,
                    disabled=True,
                ),
            )
            return view

        selects: list[discord.ui.Select] = []
        if len(options) <= DISCORD_SELECT_MAX:
            selects.append(
                discord.ui.Select(
                    custom_id=SELECT_ID,
                    placeholder="Select a model…",
                    options=options,
                    min_values=1,
                    max_values=1,
                ),
            )
        else:
            by_provider: dict[str, list[discord.SelectOption]] = {}
            for opt in options:
                by_provider.setdefault(opt.value.split(":", 1)[0], []).append(opt)
            for provider_id, opts in by_provider.items():
                for i in range(0, len(opts), DISCORD_SELECT_MAX):
                    selects.append(
                        discord.ui.Select(
                            custom_id=f"{SELECT_PROVIDER_ID}{provider_id}:{i}",
                            placeholder=f"{provider_id} — choose model…",
                            options=opts[i : i + DISCORD_SELECT_MAX],
                            min_values=1,
                            max_values=1,
                        ),
                    )

        for sel in selects[:VIEW_MAX_ROWS]:
            view.add_item(sel)
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="Reset to global default",
                custom_id=RESET_ID,
            ),
        )
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.primary,
                label="Model info",
                custom_id=INFO_ID,
            ),
        )
        return view

    # ── actions (mirror official ModelCommandHandler) ────────────────────
    async def _model_switch(
        self,
        interaction: discord.Interaction,
        spec: str,
    ) -> None:
        workspace = self._workspace
        if workspace is None:
            await self._safe_respond_error(interaction)
            return
        from qwenpaw.config.config import ModelSlotConfig as ModelSlot
        from qwenpaw.config.config import save_agent_config
        from qwenpaw.providers.provider_manager import ProviderManager

        parts = spec.split(":", 1)
        if len(parts) != 2:
            await self._flash_error(interaction, "Invalid model spec.")
            return
        provider_id, model_id = parts[0].strip(), parts[1].strip()

        manager = ProviderManager.get_instance()
        provider = manager.get_provider(provider_id)
        if provider is None:
            await self._flash_error(
                interaction,
                f"Provider `{provider_id}` not found.",
            )
            return
        if not provider.has_model(model_id):
            await self._flash_error(
                interaction,
                f"Model `{model_id}` not found in provider `{provider_id}`.",
            )
            return

        agent_config = workspace.config
        agent_config.active_model = ModelSlot(
            provider_id=provider_id,
            model=model_id,
        )
        try:
            save_agent_config(agent_config.id, agent_config)
        except Exception as exc:  # noqa: BLE001
            logger.exception("model switch save failed")
            await self._flash_error(
                interaction,
                f"Failed to save configuration: {exc}",
            )
            return
        logger.info(
            "model panel switch: agent=%s provider=%s model=%s",
            agent_config.id,
            provider_id,
            model_id,
        )
        await self._send_model_panel(interaction, followup=True)

    async def _model_reset(self, interaction: discord.Interaction) -> None:
        workspace = self._workspace
        if workspace is None:
            await self._safe_respond_error(interaction)
            return
        from qwenpaw.config.config import save_agent_config
        from qwenpaw.providers.provider_manager import ProviderManager

        manager = ProviderManager.get_instance()
        global_model = manager.get_active_model()
        if global_model is None or not global_model.provider_id:
            await self._flash_error(
                interaction,
                "No global default model is configured. "
                "Please configure one in the web console first.",
            )
            return

        agent_config = workspace.config
        agent_config.active_model = None
        try:
            save_agent_config(agent_config.id, agent_config)
        except Exception as exc:  # noqa: BLE001
            logger.exception("model reset save failed")
            await self._flash_error(
                interaction,
                f"Failed to save configuration: {exc}",
            )
            return
        logger.info(
            "model panel reset: agent=%s -> global %s:%s",
            agent_config.id,
            global_model.provider_id,
            global_model.model,
        )
        await self._send_model_panel(interaction, followup=True)

    async def _model_info(self, interaction: discord.Interaction) -> None:
        workspace = self._workspace
        if workspace is None:
            await self._safe_respond_error(interaction)
            return
        from qwenpaw.providers.provider_manager import ProviderManager

        manager = ProviderManager.get_instance()
        agent_config = workspace.config

        active = agent_config.active_model
        source = "agent-specific"
        if active is None or not active.provider_id:
            active = manager.get_active_model()
            source = "global default"
        if active is None or not active.provider_id:
            await self._flash_error(
                interaction,
                "No active model to inspect.",
            )
            return

        provider = manager.get_provider(active.provider_id)
        if provider is None:
            await self._flash_error(
                interaction,
                f"Provider `{active.provider_id}` not found.",
            )
            return
        model_info = None
        for model in provider.models + provider.extra_models:
            if model.id == active.model:
                model_info = model
                break
        if model_info is None:
            await self._flash_error(
                interaction,
                f"Model `{active.model}` not found in provider "
                f"`{active.provider_id}`.",
            )
            return

        lines = [
            f"**Provider:** `{provider.id}` ({provider.name})",
            f"**Model ID:** `{model_info.id}`",
            f"**Model Name:** {model_info.name or model_info.id}",
        ]
        capabilities = []
        if model_info.supports_image:
            capabilities.append("🖼️ Image")
        if model_info.supports_video:
            capabilities.append("🎥 Video")
        if model_info.supports_multimodal is False:
            capabilities.append("📝 Text only")
        if capabilities:
            lines.append(f"**Capabilities:** {', '.join(capabilities)}")
        if model_info.probe_source:
            display = {
                "documentation": "Documentation",
                "api": "API Discovery",
                "probe": "Runtime Probe",
                "probed": "Runtime Probe",
            }.get(model_info.probe_source, model_info.probe_source)
            lines.append(f"**Source:** {display}")
        if provider.base_url:
            lines.append(f"**Base URL:** `{provider.base_url}`")
        lines.append("")
        lines.append(f"Source: *{source}*")

        embed = discord.Embed(
            title="ℹ️ Model Information",
            description="\n".join(lines),
            color=COLOR_MODEL,
        )
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="← Back to panel",
                custom_id=BACK_ID,
            ),
        )
        await interaction.response.defer()
        await interaction.edit_original_response(embed=embed, view=view)

    # ── helpers ───────────────────────────────────────────────────────────
    async def _flash_error(
        self,
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        """Replace panel content with an error message."""
        try:
            await interaction.response.defer()
            await interaction.edit_original_response(
                content=f"❌ {message}",
                embed=None,
                view=None,
            )
        except Exception:  # noqa: BLE001
            logger.debug("flash_error failed", exc_info=True)
            await self._safe_respond_error(interaction)

    async def _send_text(
        self,
        interaction: discord.Interaction,
        followup: bool,
        text: str,
    ) -> None:
        try:
            if followup:
                await interaction.response.defer()
                await interaction.edit_original_response(content=text)
            else:
                await interaction.response.send_message(content=text)
        except Exception:  # noqa: BLE001
            logger.debug("send_text failed", exc_info=True)
            await self._safe_respond_error(interaction)

    async def _safe_respond_error(self, interaction: discord.Interaction) -> None:
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(
                    content="⚠️ Model panel error.",
                )
            else:
                await interaction.response.send_message(
                    "⚠️ Model panel error.",
                    ephemeral=True,
                )
        except Exception:  # noqa: BLE001
            logger.debug("safe_respond_error failed", exc_info=True)
