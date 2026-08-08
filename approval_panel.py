# -*- coding: utf-8 -*-
"""Interactive approval panel for Discord.

Renders tool-guard approval requests as embed + buttons, backed by exactly
the same APIs the official ``ApprovalCommandHandler`` uses:

  - ApprovalService.get_request()            -> pending record
  - ApprovalService.get_all_pending_by_agent / get_pending_by_root_session
                                            -> list panel rows
  - ApprovalService.resolve_request()        -> approve/deny/cancel
  - approval_display_fields()                -> is_generalized / targets

Mapping to the official text command (1:1):
  approve button           -> /approval approve <id>            (scope=EXACT)
  approve pattern button   -> /approval approve <id> --pattern  (scope=SIMILAR)
  deny button              -> /approval deny <id>
  cancel button            -> /approval cancel <id>
  list panel               -> /approval list --all | list

Design constraints:
  - Actionable by the original requester (``pending.user_id``), members of
    the same shared guild channel (``guild:<channel_id>``), or Discord
    admins.  The official text command has no permission check; the panel
    only guards against accidental clicks.
  - Only the owning agent's requests can be resolved (same check as the
    official handler: ``pending.agent_id == current agent``).
  - Approve Pattern is offered only when the approval is generalized
    (``display.is_generalized`` and ``similar_target != exact_target``),
    matching the console / ACP UI.
  - Component interactions are routed by custom_id prefix ``bd_approval:``.
"""
from __future__ import annotations

import logging
import time
from typing import Any

import discord

logger = logging.getLogger("qwenpaw.better_discord")

# Custom-id namespace for approval-panel components.
PANEL_PREFIX = "bd_approval:"
SELECT_ID = f"{PANEL_PREFIX}select"
APPROVE_ID = f"{PANEL_PREFIX}approve:"
APPROVE_PATTERN_ID = f"{PANEL_PREFIX}approve_pattern:"
DENY_ID = f"{PANEL_PREFIX}deny:"
CANCEL_ID = f"{PANEL_PREFIX}cancel:"
REFRESH_ID = f"{PANEL_PREFIX}refresh:"
TOGGLE_ID = f"{PANEL_PREFIX}toggle:"
BACK_ID = f"{PANEL_PREFIX}back:"

DISCORD_SELECT_MAX = 25
DISCORD_EMBED_LIST_MAX = 10  # pending rows rendered in the embed description

COLOR_APPROVAL = 0x5865F2
COLOR_APPROVED = 0x57F287
COLOR_DENIED = 0xFEE75C

_SEVERITY_EMOJI = {
    "CRITICAL": "🔴",
    "HIGH": "🔴",
    "MEDIUM": "🟡",
    "LOW": "🟢",
    "INFO": "ℹ️",
}

_ACTION_LABEL = {
    "approve": "✅ 已批准",
    "approve_pattern": "✅ 已批准 (Pattern)",
    "deny": "🚫 已拒絕",
    "cancel": "🗑️ 已取消",
}


class ApprovalPanelMixin:
    """Interactive /approval panel on top of BetterDiscordChannel."""

    # ── public entry: slash /approval (no args) ─────────────────────────────
    async def open_approval_panel(self, interaction: discord.Interaction) -> None:
        """Reply to a /approval invocation with the interactive list panel."""
        try:
            await self._send_approval_panel(interaction, followup=False, mode="all")
        except Exception:
            logger.exception("open_approval_panel failed")
            await self._safe_respond_error(interaction)

    # ── public entry: component callback ─────────────────────────────────────
    async def handle_approval_component(self, interaction: discord.Interaction) -> bool:
        """Handle an approval-panel component interaction.

        Returns True if the interaction belonged to the approval panel.
        """
        data = interaction.data if isinstance(interaction.data, dict) else {}
        cid = str(data.get("custom_id", ""))
        if not cid.startswith(PANEL_PREFIX):
            return False
        try:
            await self._route_approval_component(interaction, cid)
        except Exception:
            logger.exception("approval panel component failed")
            await self._safe_respond_error(interaction)
        return True

    # ── routing ──────────────────────────────────────────────────────────────
    async def _route_approval_component(
        self,
        interaction: discord.Interaction,
        cid: str,
    ) -> None:
        if cid == SELECT_ID:
            data = interaction.data if isinstance(interaction.data, dict) else {}
            values = data.get("values") or []
            if values:
                await self._show_request_card(
                    interaction,
                    str(values[0]),
                    followup=True,
                    back_mode=None,  # back goes to the list panel (all)
                )
        elif cid.startswith(APPROVE_ID):
            await self._handle_approval_action(
                interaction,
                "approve",
                cid[len(APPROVE_ID):],
            )
        elif cid.startswith(APPROVE_PATTERN_ID):
            await self._handle_approval_action(
                interaction,
                "approve_pattern",
                cid[len(APPROVE_PATTERN_ID):],
            )
        elif cid.startswith(DENY_ID):
            await self._handle_approval_action(
                interaction,
                "deny",
                cid[len(DENY_ID):],
            )
        elif cid.startswith(CANCEL_ID):
            await self._handle_approval_action(
                interaction,
                "cancel",
                cid[len(CANCEL_ID):],
            )
        elif cid.startswith(REFRESH_ID):
            mode = cid[len(REFRESH_ID):] or "all"
            await self._send_approval_panel(
                interaction,
                followup=True,
                mode=mode if mode in ("all", "current") else "all",
            )
        elif cid.startswith(TOGGLE_ID):
            mode = cid[len(TOGGLE_ID):] or "current"
            await self._send_approval_panel(
                interaction,
                followup=True,
                mode=mode if mode in ("all", "current") else "current",
            )
        elif cid.startswith(BACK_ID):
            mode = cid[len(BACK_ID):] or "all"
            await self._send_approval_panel(
                interaction,
                followup=True,
                mode=mode if mode in ("all", "current") else "all",
            )

    # ── list panel ───────────────────────────────────────────────────────────
    async def _send_approval_panel(
        self,
        interaction: discord.Interaction,
        *,
        followup: bool,
        mode: str,
    ) -> None:
        embed, view = await self._build_approval_panel(interaction, mode=mode)
        if followup:
            await interaction.response.defer()
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view)

    async def _build_approval_panel(
        self,
        interaction: discord.Interaction,
        *,
        mode: str,
    ) -> tuple[discord.Embed, discord.ui.View]:
        svc = self._get_approval_service()
        agent_id = self._current_agent_id()

        if mode == "current":
            root = self._root_session_id_from_interaction(interaction)
            pending_list = await svc.get_pending_by_root_session(root)
            scope_label = "current session"
        else:
            pending_list = await svc.get_all_pending_by_agent(agent_id)
            scope_label = "all sessions"

        embed = discord.Embed(title="🛡️ Approval Panel", color=COLOR_APPROVAL)
        if not pending_list:
            embed.description = "✅ 無待審批工具"
            view = discord.ui.View(timeout=None)
            view.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.secondary,
                    label="🔄 Refresh",
                    custom_id=f"{REFRESH_ID}{mode}",
                ),
            )
            view.add_item(self._toggle_button(mode))
            return embed, view

        lines = []
        for i, p in enumerate(pending_list[:DISCORD_EMBED_LIST_MAX], 1):
            sev = _SEVERITY_EMOJI.get(str(p.severity).upper(), "⚪")
            elapsed = int(time.time() - p.created_at)
            session = ""
            if mode == "all" and getattr(p, "session_id", None):
                is_sub = getattr(p, "root_session_id", None) != p.session_id
                session = (
                    f" [子Session: `{p.session_id[:8]}`]"
                    if is_sub
                    else f" [Session: `{p.session_id[:8]}`]"
                )
            lines.append(
                f"{i}. `{p.tool_name}` {sev} {str(p.severity).upper()} "
                f"- {elapsed}s 前{session}",
            )
            lines.append(
                f"    ID: `{p.request_id[:16]}` • 發現問題: {p.findings_count}",
            )
        if len(pending_list) > DISCORD_EMBED_LIST_MAX:
            lines.append(
                f"\n*... 其餘 {len(pending_list) - DISCORD_EMBED_LIST_MAX} 筆未顯示*",
            )
        embed.description = "\n".join(lines)
        embed.set_footer(
            text=f"共 {len(pending_list)} 筆待審批 ({scope_label}) • "
            f"選擇下方請求以查看詳情",
        )

        view = discord.ui.View(timeout=None)
        options = []
        for p in pending_list[:DISCORD_SELECT_MAX]:
            label = str(p.tool_name)[:100] or "unknown"
            desc = (
                f"{str(p.severity).upper()} · "
                f"{int(time.time() - p.created_at)}s ago"
            )
            options.append(
                discord.SelectOption(
                    label=label,
                    value=p.request_id,
                    description=desc[:100],
                ),
            )
        view.add_item(
            discord.ui.Select(
                custom_id=SELECT_ID,
                placeholder="選擇請求以查看詳情…",
                options=options,
                min_values=1,
                max_values=1,
            ),
        )
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="🔄 Refresh",
                custom_id=f"{REFRESH_ID}{mode}",
            ),
        )
        view.add_item(self._toggle_button(mode))
        return embed, view

    def _toggle_button(self, mode: str) -> discord.ui.Button:
        if mode == "current":
            return discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="📋 Show all sessions",
                custom_id=f"{TOGGLE_ID}all",
            )
        return discord.ui.Button(
            style=discord.ButtonStyle.secondary,
            label="📋 Current session only",
            custom_id=f"{TOGGLE_ID}current",
        )

    # ── single-request card ──────────────────────────────────────────────────
    async def _show_request_card(
        self,
        interaction: discord.Interaction,
        request_id: str,
        *,
        followup: bool,
        back_mode: str | None,
    ) -> None:
        svc = self._get_approval_service()
        pending = await svc.get_request(request_id)
        if pending is None:
            await self._flash_click_error(
                interaction,
                "❌ 審批請求不存在或已過期。",
            )
            return
        embed, view = await self._build_request_card(
            pending,
            back_mode=back_mode,
        )
        if followup:
            await interaction.response.defer()
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.send_message(embed=embed, view=view)

    async def _build_request_card(
        self,
        pending: Any,
        *,
        back_mode: str | None = None,
    ) -> tuple[discord.Embed, discord.ui.View]:
        from qwenpaw.app.approvals.display import approval_display_fields

        sev = str(pending.severity).upper()
        sev_emoji = _SEVERITY_EMOJI.get(sev, "⚪")

        embed = discord.Embed(
            title="🛡️ Approval Required",
            color=COLOR_APPROVAL,
        )
        embed.add_field(name="Tool", value=f"`{pending.tool_name}`", inline=True)
        embed.add_field(
            name="Severity",
            value=f"{sev_emoji} {sev}",
            inline=True,
        )
        embed.add_field(
            name="Findings",
            value=str(pending.findings_count),
            inline=True,
        )
        embed.add_field(
            name="Request ID",
            value=f"`{pending.request_id}`",
            inline=False,
        )

        display = approval_display_fields(pending)
        if display.get("exact_target"):
            target = display["exact_target"]
            embed.add_field(
                name="Target",
                value=f"`{target[:1000]}`",
                inline=False,
            )
        if getattr(pending, "result_summary", None):
            summary = str(pending.result_summary)[:1000]
            embed.add_field(name="Risk Details", value=summary, inline=False)

        elapsed = int(time.time() - pending.created_at)
        embed.set_footer(
            text=f"請求 {elapsed}s 前 • 由 {pending.user_id} 觸發",
        )

        is_generalized = bool(
            display.get("is_generalized")
            and display.get("similar_target")
            and display.get("similar_target") != display.get("exact_target")
        )

        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.success,
                label="✅ Approve",
                custom_id=f"{APPROVE_ID}{pending.request_id}",
            ),
        )
        if is_generalized:
            view.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.success,
                    label="🧠 Approve Pattern",
                    custom_id=f"{APPROVE_PATTERN_ID}{pending.request_id}",
                ),
            )
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.danger,
                label="🚫 Deny",
                custom_id=f"{DENY_ID}{pending.request_id}",
            ),
        )
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                label="🗑️ Cancel",
                custom_id=f"{CANCEL_ID}{pending.request_id}",
            ),
        )
        if back_mode is not None:
            view.add_item(
                discord.ui.Button(
                    style=discord.ButtonStyle.secondary,
                    label="← Back to list",
                    custom_id=f"{BACK_ID}{back_mode}",
                ),
            )
        return embed, view

    # ── notification interception ────────────────────────────────────────────
    async def send_approval_notification(
        self,
        *,
        session_id: str,
        user_id: str,
        request_id: str,
        tool_name: str,
        severity: str,
        result_summary: str,
        channel_meta: dict[str, Any] | None = None,
    ) -> None:
        """Render an approval notification as an interactive Discord card.

        Replaces the base-channel plain-text fallback with the embed +
        Approve/Deny card.  Falls back to the official implementation when
        the client or pending record is unavailable.
        """
        try:
            svc = self._get_approval_service()
            pending = await svc.get_request(request_id)
            if pending is None:
                return await super().send_approval_notification(
                    session_id=session_id,
                    user_id=user_id,
                    request_id=request_id,
                    tool_name=tool_name,
                    severity=severity,
                    result_summary=result_summary,
                    channel_meta=channel_meta,
                )
            embed, view = await self._build_request_card(pending)
            target = await self._resolve_approval_target(
                session_id=session_id,
                user_id=user_id,
                channel_meta=channel_meta,
            )
            if target is None:
                return await super().send_approval_notification(
                    session_id=session_id,
                    user_id=user_id,
                    request_id=request_id,
                    tool_name=tool_name,
                    severity=severity,
                    result_summary=result_summary,
                    channel_meta=channel_meta,
                )
            await target.send(embed=embed, view=view)
        except Exception:
            logger.exception(
                "approval panel notification failed; falling back",
            )
            await super().send_approval_notification(
                session_id=session_id,
                user_id=user_id,
                request_id=request_id,
                tool_name=tool_name,
                severity=severity,
                result_summary=result_summary,
                channel_meta=channel_meta,
            )

    async def _resolve_approval_target(
        self,
        *,
        session_id: str,
        user_id: str,
        channel_meta: dict[str, Any] | None,
    ) -> Any:
        to_handle = self.to_handle_from_target(
            user_id=user_id,
            session_id=session_id,
        )
        send_meta: dict[str, Any] = dict(channel_meta or {})
        send_meta.setdefault("session_id", session_id)
        send_meta.setdefault("user_id", user_id)
        return await self._resolve_target(to_handle, send_meta)

    # ── actions ──────────────────────────────────────────────────────────────
    async def _handle_approval_action(
        self,
        interaction: discord.Interaction,
        action: str,
        request_id: str,
    ) -> None:
        if not request_id:
            await self._flash_click_error(interaction, "❌ 缺少請求 ID。")
            return

        svc = self._get_approval_service()
        pending = await svc.get_request(request_id)
        if pending is None:
            await self._flash_click_error(
                interaction,
                "❌ 審批請求不存在或已過期。",
            )
            return
        if not self._approval_authorized(interaction, pending):
            await self._flash_click_error(
                interaction,
                "❌ 無權限操作此審批。",
            )
            return
        if not self._approval_owns_agent(pending):
            await self._flash_click_error(
                interaction,
                f"❌ 無法審批其他 Agent 的工具請求 "
                f"(`{pending.agent_id}`)。",
            )
            return

        from qwenpaw.security.tool_guard.approval import (
            ApprovalDecision,
            ApprovalScope,
        )

        if action == "approve":
            decision, scope = ApprovalDecision.APPROVED, ApprovalScope.EXACT
        elif action == "approve_pattern":
            decision, scope = ApprovalDecision.APPROVED, ApprovalScope.SIMILAR
        elif action == "deny":
            decision, scope = ApprovalDecision.DENIED, None
        elif action == "cancel":
            decision, scope = ApprovalDecision.DENIED, None
        else:
            await self._flash_click_error(interaction, "❌ 未知操作。")
            return

        resolved = await svc.resolve_request(
            request_id,
            decision,
            scope=scope,
        )
        if resolved is None:
            await self._flash_click_error(
                interaction,
                "❌ 審批請求不存在或已過期。",
            )
            return

        label = _ACTION_LABEL.get(action, "已處理")
        color = COLOR_APPROVED if "approve" in action else COLOR_DENIED
        embed = discord.Embed(title=label, color=color)
        embed.add_field(
            name="Tool",
            value=f"`{resolved.tool_name}`",
            inline=True,
        )
        embed.add_field(
            name="Request ID",
            value=f"`{resolved.request_id[:16]}`",
            inline=True,
        )
        embed.set_footer(
            text=f"by {interaction.user.display_name}",
        )
        await interaction.response.defer()
        await interaction.edit_original_response(embed=embed, view=None)
        logger.info(
            "approval panel: %s request=%s tool=%s actor=%s scope=%s",
            action,
            request_id[:8],
            resolved.tool_name,
            interaction.user.id,
            scope.value if scope else "none",
        )

    # ── permissions ──────────────────────────────────────────────────────────
    def _approval_authorized(
        self,
        interaction: discord.Interaction,
        pending: Any,
    ) -> bool:
        """Original requester, shared-guild member, or Discord admin."""
        user_id = str(getattr(interaction, "user", None).id) if getattr(interaction, "user", None) else ""
        pending_user = str(getattr(pending, "user_id", "") or "")
        # 1. The original requester (numeric user id).
        if pending_user and pending_user == user_id:
            return True
        # 2. Shared guild chat: requests are owned by guild:<channel_id>.
        channel_id = getattr(interaction, "channel_id", None)
        if pending_user and channel_id is not None:
            if pending_user == f"guild:{channel_id}":
                return True
        # 3. Discord administrator / guild owner.
        try:
            user = interaction.user
            perms = getattr(user, "guild_permissions", None)
            if perms is not None and getattr(perms, "administrator", False):
                return True
            guild = getattr(interaction, "guild", None)
            if guild is not None and getattr(guild, "owner", None) is not None:
                if getattr(guild.owner, "id", None) == getattr(user, "id", None):
                    return True
        except Exception:  # noqa: BLE001
            logger.debug("approval permission check failed", exc_info=True)
        return False

    def _approval_owns_agent(self, pending: Any) -> bool:
        """Only the owning agent can resolve a request (official check)."""
        return str(getattr(pending, "agent_id", "")) == self._current_agent_id()

    # ── helpers ──────────────────────────────────────────────────────────────
    @staticmethod
    def _get_approval_service() -> Any:
        from qwenpaw.app.approvals import get_approval_service

        return get_approval_service()

    def _current_agent_id(self) -> str:
        ws = getattr(self, "_workspace", None)
        if ws is not None and getattr(ws, "config", None) is not None:
            return str(getattr(ws.config, "id", "") or "default")
        return "default"

    @staticmethod
    def _root_session_id_from_interaction(
        interaction: discord.Interaction,
    ) -> str:
        """Guild channels share one session per channel; DMs are per user."""
        if getattr(interaction, "guild_id", None):
            return f"discord:ch:{interaction.channel_id}"
        return f"discord:dm:{interaction.user.id}"

    async def _flash_click_error(
        self,
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        """Ephemeral error so the card/panel stays intact."""
        try:
            if interaction.response.is_done():
                await interaction.followup.send(content=message, ephemeral=True)
            else:
                await interaction.response.send_message(
                    content=message,
                    ephemeral=True,
                )
        except Exception:  # noqa: BLE001
            logger.debug("flash_click_error failed", exc_info=True)
            await self._safe_respond_error(interaction)

    async def _safe_respond_error(self, interaction: discord.Interaction) -> None:
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(
                    content="⚠️ Approval panel error.",
                )
            else:
                await interaction.response.send_message(
                    "⚠️ Approval panel error.",
                    ephemeral=True,
                )
        except Exception:  # noqa: BLE001
            logger.debug("safe_respond_error failed", exc_info=True)
