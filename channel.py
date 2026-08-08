# -*- coding: utf-8 -*-
"""BetterDiscordChannel: enhanced Discord channel for QwenPaw.

Composes the feature mixins (sending, embeds, threads, typing, slash) on
top of the built-in :class:`DiscordChannel` and wires the lifecycle hooks,
event interception, and streaming paths together.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import discord
from qwenpaw.schemas import ContentType, MessageType, RunStatus, TextContent

from qwenpaw.app.channels.base import OnReplySent, ProcessHandler
from qwenpaw.app.channels.discord_.channel import DiscordChannel

from .approval_panel import ApprovalPanelMixin
from .content import extract_text
from .embeds import EmbedMixin, TOOL_TYPES
from .indicators import TypingMixin
from .model_panel import ModelPanelMixin
from .sender import SendMixin
from .slash import SlashMixin
from .threads import ThreadMixin

logger = logging.getLogger("qwenpaw.better_discord")

__version__ = "1.3.0"


class BetterDiscordChannel(
    SendMixin,
    EmbedMixin,
    ThreadMixin,
    TypingMixin,
    SlashMixin,
    ModelPanelMixin,
    ApprovalPanelMixin,
    DiscordChannel,
):
    """Enhanced Discord channel with embed cards, typing indicators, thinking
    threads, table→image rendering, and dynamic slash commands."""

    channel = "better_discord"  # Plugin channel key (built-in "discord" is reserved)

    # ── defaults (overridable via config) ───────────────────────────────────
    color_call = 0x5865F2
    color_output = 0x57F287
    color_thinking = 0xFEE75C
    color_help = 0xED4245
    color_model = 0xEB459E
    color_memory = 0x2B2D31
    max_field_len = 900
    max_output_len = 1800
    max_call_arg_len = 1200
    embed_arg_len = 800
    show_tool_details = True
    filter_tool_messages = False
    filter_thinking = False
    thread_auto_archive = 1440
    thread_name = "💬 thinking..."
    typing_interval = 8
    rename_model = ""
    workspace_dir: Path | None = None
    # How long a cron/proactive thinking thread stays active after the last
    # tool/reasoning event written into it (sliding window).  A single cron
    # run may emit several intermediate MESSAGE events (agent reports) and
    # keeps producing tool events, so the thread must NOT be reset on each
    # message.  Instead we reuse the same thread while tool events keep
    # flowing, and create a fresh one once the window expires (e.g. the next
    # day's run, or a manual `cron run` issued minutes later).
    cron_thread_ttl = 300  # seconds (5 minutes)

    def __init__(self, **kwargs: Any) -> None:
        # Pop BetterDiscord-specific kwargs before passing the rest to
        # the parent DiscordChannel (parent does not accept them).
        self.show_tool_details = kwargs.pop("show_tool_details", True)
        self.filter_tool_messages = kwargs.pop("filter_tool_messages", False)
        self.filter_thinking = kwargs.pop("filter_thinking", False)
        self.thread_auto_archive = kwargs.pop("thread_auto_archive", 1440)
        self.typing_interval = kwargs.pop("typing_interval", 8)
        self.rename_model = kwargs.pop("rename_model", "")
        workspace_dir = kwargs.pop("workspace_dir", None)
        client = kwargs.pop("client", None)
        bot = kwargs.pop("bot", None)
        super().__init__(**kwargs)
        # Only override self._client if explicitly provided in kwargs;
        # otherwise keep the one created by parent DiscordChannel.__init__.
        if client is not None or bot is not None:
            self._client = client or bot
        self.workspace_dir = workspace_dir
        self._typing_tasks: dict[str, asyncio.Task] = {}
        self._active_thread_id: str | None = None
        self._active_channel_id: str | None = None
        self._active_user_text: str | None = None
        self._active_reply_text: str | None = None
        # Cron / proactive-send thinking thread (no trigger message available)
        # One thread per cron run; run boundaries come from the runtime hooks
        # (cron_run_begin / cron_run_end), NOT from a time window.
        self._cron_thread_id: str | None = None
        self._cron_anchor_msg_id: str | None = None
        self._cron_thread_last_activity: float | None = None
        # True while a cron run is executing (PRE_EXECUTE..FINALLY hooks).
        self._cron_active: bool = False
        # Buffered latest assistant message of the current cron run; flushed
        # to the main channel by cron_run_end() so only the final reply shows.
        self._cron_pending_message: tuple | None = None
        # Native reply tracking
        self._active_trigger_msg_id: str | None = None
        self._is_final_reply: bool = False
        # Slash command tracking
        self._pending_slash: dict[str, discord.Interaction] = {}
        self._slash_started: dict[str, float] = {}

        logger.info("BetterDiscord v%s initialized", __version__)
        self._cleanup_stale_table_temps()

        if self.enabled and self._client is not None:
            self._cmd_tree = discord.app_commands.CommandTree(self._client)

            @self._client.event
            async def on_interaction(interaction: discord.Interaction) -> None:
                # Route panel component interactions (select/buttons)
                # before falling through to the slash command tree.
                if interaction.type == discord.InteractionType.component:
                    if await self.handle_model_component(interaction):
                        return
                    if await self.handle_approval_component(interaction):
                        return
                await self._cmd_tree.interaction(interaction)

            @self._client.event
            async def on_ready() -> None:
                try:
                    await self.register_slash_commands()
                    await self._cmd_tree.sync()
                    logger.info("Slash commands synced (%s)", self._client.user)
                except Exception:
                    logger.error("Failed to sync slash commands", exc_info=True)

    # ── factory methods ─────────────────────────────────────────────────────

    @classmethod
    def from_env(cls, process: ProcessHandler, on_reply_sent: OnReplySent = None) -> "BetterDiscordChannel":
        return cls(
            process=process,
            enabled=os.getenv("DISCORD_CHANNEL_ENABLED", "0") == "1",
            token=os.getenv("DISCORD_BOT_TOKEN", ""),
            http_proxy=os.getenv("DISCORD_HTTP_PROXY", ""),
            http_proxy_auth=os.getenv("DISCORD_HTTP_PROXY_AUTH", ""),
            bot_prefix=os.getenv("DISCORD_BOT_PREFIX", ""),
            on_reply_sent=on_reply_sent,
            dm_policy=os.getenv("DISCORD_DM_POLICY", "open"),
            group_policy=os.getenv("DISCORD_GROUP_POLICY", "open"),
            allow_from=[],
            deny_message=os.getenv("DISCORD_DENY_MESSAGE", ""),
            require_mention=os.getenv("DISCORD_REQUIRE_MENTION", "0") == "1",
            accept_bot_messages=os.getenv("DISCORD_ACCEPT_BOT_MESSAGES", "0") == "1",
        )

    @classmethod
    def from_config(cls, process: ProcessHandler, config: Any, on_reply_sent: OnReplySent = None,
                    show_tool_details: bool = True, filter_tool_messages: bool = False,
                    filter_thinking: bool = False, workspace_dir: Path | None = None,
                    ) -> "BetterDiscordChannel":
        c = config if isinstance(config, dict) else getattr(config, "model_dump", lambda: vars(config))()
        s = lambda k: (c.get(k) or "").strip()
        return cls(
            process=process,
            enabled=bool(c.get("enabled", False)),
            token=s("bot_token"),
            http_proxy=s("http_proxy"),
            http_proxy_auth=s("http_proxy_auth"),
            bot_prefix=s("bot_prefix"),
            on_reply_sent=on_reply_sent,
            show_tool_details=show_tool_details,
            filter_tool_messages=filter_tool_messages,
            filter_thinking=filter_thinking,
            dm_policy=c.get("dm_policy") or "open",
            group_policy=c.get("group_policy") or "open",
            allow_from=c.get("allow_from") or [],
            deny_message=s("deny_message"),
            require_mention=c.get("require_mention", False),
            accept_bot_messages=c.get("accept_bot_messages", False),
        )

    # ── request construction (shared session + sender prefix) ───────────────

    def build_agent_request_from_native(self, native_payload: Any) -> Any:
        """Build AgentRequest from Discord native payload.

        Two BetterDiscord enhancements on top of the official channel:

        1. Shared per-channel session (guild channels)
           The framework's chat lookup key is (session_id, user_id,
           channel).  Every message in a guild channel already resolves to
           the same session_id (``discord:ch:<id>``), but different users
           still get separate chats — hence separate contexts.  By
           normalizing ``request.user_id`` to ``guild:<channel_id>`` for
           guild channels, everyone in the channel joins the SAME chat
           context.  Access control is unaffected: the framework
           authorizes via ``acl_sender_id`` (the real sender), not
           ``request.user_id``.

        2. Per-message sender prefix
           Every user text in a guild channel is prefixed with the human
           readable display name and the numeric user id, e.g.
           ``阿喜(123456789012345678): 你好`` so the LLM always knows who
           said what, even inside a shared conversation.
        """
        payload = native_payload if isinstance(native_payload, dict) else {}
        meta = payload.get("meta") or {}
        user_id = str(meta.get("user_id") or payload.get("sender_id") or "")
        channel_id = meta.get("channel_id") or ""
        is_dm = bool(meta.get("is_dm"))

        # The framework may build the SAME native payload twice per message:
        # ``_consume_one_request`` calls ``_payload_to_request`` and then
        # ``_consume_with_tracker`` hands the same native payload to the
        # task tracker, whose ``_stream_with_tracker`` builds it again.
        # The request's ``Message.content`` references the payload's own
        # ``content_parts`` list directly, so a naive in-place sender
        # prefix below would poison the payload and the second build would
        # prefix the already-prefixed text again (doubled prefix in the
        # LLM context).  Build from fresh copies of the text parts instead.
        if not is_dm and isinstance(payload.get("content_parts"), list):
            fresh = [
                part.model_copy()
                if (
                    getattr(part, "type", None) == ContentType.TEXT
                    and hasattr(part, "model_copy")
                )
                else part
                for part in payload["content_parts"]
            ]
            payload = dict(payload)
            payload["content_parts"] = fresh

        request = super().build_agent_request_from_native(payload)

        if is_dm or not channel_id:
            # DM / group-DM / unknown: keep the official per-user behavior.
            return request

        # Guild channel: share one chat context for the whole channel.
        request.user_id = f"guild:{channel_id}"

        # Slash invocations must keep their exact "/cmd" text — CommandHandler
        # matches on the raw command string and would not recognize a
        # prefixed variant like "阿喜(123): /new".
        if meta.get("is_slash"):
            return request

        # Prefix every user text with the real sender's info.
        display = self._resolve_display_name(
            user_id,
            meta,
            fallback_name=payload.get("sender_id") or "",
        )
        prefix = f"{display}({user_id}): "
        for msg in getattr(request, "input", None) or []:
            content = getattr(msg, "content", None)
            if not isinstance(content, list):
                continue
            for part in content:
                if getattr(part, "type", None) == ContentType.TEXT:
                    text = getattr(part, "text", "") or ""
                    if text.strip():
                        part.text = f"{prefix}{text}"

        return request

    def _resolve_display_name(
        self,
        user_id: str,
        meta: dict,
        fallback_name: str = "",
    ) -> str:
        """Best-effort human readable name for a user.

        Priority: guild nickname (``Member.display_name``) > global_name >
        username > raw user id.  Only reads discord.py's in-memory cache
        (synchronous, no race, no network round-trip).

        ``fallback_name`` is the native payload's ``sender_id``, i.e.
        ``str(message.author)`` (the user's Discord username, possibly
        ``name#discriminator`` on legacy accounts).  It is a strictly
        better fallback than the raw numeric id: the official channel
        never puts a name into ``meta`` and the gateway intents do not
        include ``members``, so the discord.py caches are usually empty
        and the old code always degraded to ``ID(ID)``.
        """
        cached_name = (meta.get("user_name") or "").strip()
        if cached_name:
            return cached_name
        client = getattr(self, "_client", None)
        if client is not None:
            try:
                uid = int(user_id)
                cid = meta.get("channel_id")
                if cid:
                    ch = client.get_channel(int(cid))
                    guild = getattr(ch, "guild", None)
                    member = guild.get_member(uid) if guild is not None else None
                    if member is not None:
                        return member.display_name or member.name or user_id
                user = client.get_user(uid)
                if user is not None:
                    return user.global_name or user.name or user_id
            except (TypeError, ValueError):
                pass
        # Final fallback: native ``sender_id`` holds the username.  A real
        # name is far better than a raw id; strip any legacy #discriminator
        # and refuse purely numeric strings (defensive, id-like).
        fallback_name = (fallback_name or "").strip()
        if fallback_name and not fallback_name.isdigit():
            return fallback_name.split("#")[0]
        return user_id

    # ── lifecycle hooks ─────────────────────────────────────────────────────

    async def _before_consume_process(self, request: Any) -> None:
        await super()._before_consume_process(request)
        cid = self._get_channel_id(request)
        if cid:
            self._active_channel_id = cid
            self._start_typing(cid)
        # Capture trigger message_id for native reply
        meta = getattr(request, "channel_meta", {}) or {}
        mid = meta.get("message_id")
        if mid:
            self._active_trigger_msg_id = str(mid)
        for msg in reversed(getattr(request, "input", None) or []):
            if getattr(msg, "role", None) == "user":
                self._active_user_text = extract_text(getattr(msg, "content", ""))
                break

    async def _on_process_completed(self, request: Any, to_handle: str, send_meta: dict[str, Any]) -> None:
        self._stop_typing(self._active_channel_id)
        # Capture values before they are cleared
        cid = self._active_channel_id
        reply = self._active_reply_text or ""
        user = self._active_user_text or ""
        tid = self._active_thread_id
        # Rename thinking thread with LLM-generated title
        if tid and (user or reply):
            asyncio.create_task(self.rename_thread(tid, user, reply))
        self._active_thread_id = self._active_channel_id = None
        self._active_user_text = self._active_reply_text = None
        # Reset native reply state
        self._active_trigger_msg_id = None
        self._is_final_reply = False
        cid2 = self._get_channel_id(request)
        if cid2:
            self._pending_slash.pop(cid2, None)
            self._slash_started.pop(cid2, None)
        await super()._on_process_completed(request, to_handle, send_meta)

    async def _on_consume_error(self, request: Any, to_handle: str, err_text: str) -> None:
        self._stop_typing(self._active_channel_id)
        self._active_thread_id = self._active_channel_id = None
        self._active_user_text = self._active_reply_text = None
        # Reset native reply state
        self._active_trigger_msg_id = None
        self._is_final_reply = False
        cid = self._get_channel_id(request)
        if cid:
            self._pending_slash.pop(cid, None)
            self._slash_started.pop(cid, None)
        await super()._on_consume_error(request, to_handle, err_text)

    # ── streaming / event interception ──────────────────────────────────────

    async def send_event(self, *, user_id: str, session_id: str, event: Any,
                         meta: dict | None = None) -> None:
        """Route cron / proactive tool & reasoning events into a dedicated
        thinking thread (anchor message "任務名稱 : …" + thread).

        Normal interactive conversations flow through
        ``on_event_message_completed`` instead, so this override only
        affects the cron / proactive-send path (CronExecutor → send_event).
        """
        obj = getattr(event, "object", None)
        status = getattr(event, "status", None)
        if obj != "message" or status != RunStatus.Completed:
            return

        msg_type = getattr(event, "type", None)
        meta = dict(meta or {})

        # Tool / reasoning events during a cron run → thread (no trigger msg).
        if msg_type in TOOL_TYPES or msg_type == MessageType.REASONING:
            if not meta.get("message_id"):
                thread_id = await self._ensure_cron_thread(session_id, meta)
                if thread_id:
                    self._cron_thread_last_activity = time.time()
                    embed = self.build_embed(event)
                    if embed:
                        await self.send_to_thread(thread_id, embed=embed)
                    else:
                        text = self.build_fallback_text(event)
                        if text:
                            await self.send_to_thread(thread_id, text=text)
                    return
        # Final reply (normal message) → main channel.  During a cron run we
        # buffer it here and only flush the LAST message when the run ends
        # (cron_run_end, triggered by the FINALLY runtime hook).  That way
        # intermediate agent progress messages never leak into the main
        # channel — only the true final reply is delivered.
        if self._cron_active:
            self._cron_pending_message = (user_id, session_id, event, meta)
            return
        await super().send_event(
            user_id=user_id,
            session_id=session_id,
            event=event,
            meta=meta,
        )

    # ── cron run lifecycle (driven by runtime hooks) ────────────────────────

    async def cron_run_begin(self, *, session_id: str, job_name: str) -> None:
        """Start a cron run: force a fresh thinking thread for THIS run.

        Called by the PRE_EXECUTE runtime hook before any agent event is
        emitted, so the anchor + thread already exist before the agent's
        first output (no more "agent speaks first, then a thread appears").

        A new run never reuses a previous run's thread — state from the
        last run was cleared by cron_run_end().
        """
        # Force a fresh thread: each cron run owns its own anchor + thread.
        self._cron_thread_id = None
        self._cron_anchor_msg_id = None
        self._cron_thread_last_activity = None
        self._cron_pending_message = None
        self._cron_active = True
        await self._ensure_cron_thread(session_id, {"job_name": job_name})

    async def cron_run_end(self, *, session_id: str) -> None:
        """Finish a cron run: flush the buffered final reply to the main
        channel and reset run state so the next run starts completely fresh.

        Called by the FINALLY runtime hook, i.e. after the whole event
        stream — including the final reply emitted by ``envelope.finalize()``
        — has been delivered to ``send_event``.
        """
        self._cron_active = False
        pending = self._cron_pending_message
        self._cron_pending_message = None
        self._cron_thread_id = None
        self._cron_anchor_msg_id = None
        self._cron_thread_last_activity = None
        if pending:
            user_id, sess, event, meta = pending
            try:
                await super().send_event(
                    user_id=user_id,
                    session_id=sess,
                    event=event,
                    meta=meta,
                )
            except Exception:
                logger.warning(
                    "cron_run_end: failed to flush final reply",
                    exc_info=True,
                )

    async def _ensure_cron_thread(self, session_id: str, meta: dict) -> str | None:
        """Create (once per cron run) the thinking thread for a cron job.

        Sends an anchor message ``任務名稱 : <job_name>`` to the target
        channel, then creates a thread on it.  Subsequent tool/reasoning
        events for the same run are routed into that thread.

        Thread lifecycle is driven by the runtime hooks:
        ``cron_run_begin`` (PRE_EXECUTE) clears state and creates the
        thread up front; ``cron_run_end`` (FINALLY) clears it again.  While
        ``_cron_active`` is True the same thread is always reused, no matter
        how long the run takes.

        The sliding ``cron_thread_ttl`` window is only a fallback for when
        the hooks did not run (e.g. plugin loaded without hook registration)
        — it prevents an abandoned thread from being reused across runs.
        """
        if self._cron_thread_id:
            # Same run → always reuse (run boundary is defined by hooks,
            # not by time).
            if self._cron_active:
                return self._cron_thread_id
            # Fallback (hooks inactive): reuse while the window is fresh.
            if (
                self._cron_thread_last_activity is not None
                and time.time() - self._cron_thread_last_activity < self.cron_thread_ttl
            ):
                return self._cron_thread_id
            # Expired window → clear and create a fresh thread below.
            self._cron_thread_id = None
            self._cron_anchor_msg_id = None
            self._cron_thread_last_activity = None

        # Resolve target channel from session_id (discord:ch:<id>) or meta.
        cid = meta.get("channel_id")
        if not cid:
            parts = (session_id or "").split(":")
            if len(parts) >= 3 and parts[0] == "discord" and parts[1] == "ch":
                cid = parts[2]
        if not cid:
            return None
        try:
            channel = self._client.get_channel(int(cid)) or await self._client.fetch_channel(int(cid))
        except Exception:
            logger.warning("Cron thread: cannot resolve channel %s", cid, exc_info=True)
            return None

        job_name = (meta.get("job_name") or "Cron 任務").strip()
        try:
            anchor = await channel.send(f"任務名稱 : {job_name}")
            thread = await anchor.create_thread(
                name=job_name[:100] or "💬 thinking...",
                auto_archive_duration=self.thread_auto_archive,
            )
            self._cron_thread_id = str(thread.id)
            self._cron_anchor_msg_id = str(anchor.id)
            self._cron_thread_last_activity = time.time()
            logger.info("Cron thread created: %s (anchor %s)", thread.id, anchor.id)
            return self._cron_thread_id
        except Exception:
            logger.warning("Cron thread creation failed in channel %s", cid, exc_info=True)
            return None

    async def on_streaming_end(self, request: Any, to_handle: str, event: Any,
                               send_meta: dict[str, Any], stream_type: str,
                               accumulated_text: str = "") -> None:
        # If the final streamed text contains tables, route it through the
        # table→image pipeline (short texts would otherwise be edited in
        # place, bypassing send() interception entirely).
        from .table_renderer import extract_tables

        if accumulated_text and extract_tables(accumulated_text):
            state = send_meta.pop("_discord_stream", None)
            msg = state.get("message") if state else None
            if msg is not None:
                try:
                    await msg.delete()
                except Exception:
                    logger.debug("discord: streaming end placeholder delete failed")
            parts = [TextContent(type=ContentType.TEXT, text=accumulated_text)]
            await self.send_content_parts(to_handle, parts, send_meta)
            return
        await super().on_streaming_end(
            request, to_handle, event, send_meta, stream_type, accumulated_text
        )

    async def on_event_message_completed(self, request: Any, to_handle: str,
                                         event: Any, send_meta: dict[str, Any]) -> None:
        msg_type = getattr(event, "type", None)
        event_content = getattr(event, "content", "")

        if msg_type == "message":
            text = extract_text(event_content)
            if text:
                self._active_reply_text = text
            # Inject is_final_reply flag for send()
            self._is_final_reply = True
            return await super().on_event_message_completed(request, to_handle, event, send_meta)

        if msg_type not in TOOL_TYPES and msg_type != MessageType.REASONING:
            return await super().on_event_message_completed(request, to_handle, event, send_meta)

        thread_id = await self.ensure_thread(request)
        if not thread_id:
            return await super().on_event_message_completed(request, to_handle, event, send_meta)

        embed = self.build_embed(event)
        if embed:
            await self.send_to_thread(thread_id, embed=embed)
        else:
            text = self.build_fallback_text(event)
            if text:
                await self.send_to_thread(thread_id, text=text)
            else:
                await super().on_event_message_completed(request, to_handle, event, send_meta)

    # ── context usage ───────────────────────────────────────────────────────

    async def get_context_usage_str(self) -> str:
        """Return current context-token usage, e.g. " | 12.9K/128K - 9.8%".

        Returns an empty string when usage cannot be determined.
        """
        try:
            ws = getattr(self, "_workspace", None)
            if ws is None:
                logger.info("[TokenUsage] _workspace is None")
                return ""
            ctx_mgr = getattr(ws, "context_manager", None)
            if ctx_mgr is None:
                logger.info("[TokenUsage] context_manager is None")
                return ""
            agent_ctx = ctx_mgr.get_agent_context()
            if agent_ctx is None:
                logger.info("[TokenUsage] agent_ctx is None")
                return ""
            # Determine window size (max_input_length)
            try:
                cfg = getattr(ws, "config", None)
                if cfg is not None:
                    max_input = cfg.running.max_input_length
                else:
                    max_input = 128 * 1024
            except Exception:
                max_input = 128 * 1024
            stats = await agent_ctx.estimate_tokens(max_input)
            estimated = stats.get("estimated_tokens", 0)
            ratio = stats.get("context_usage_ratio", 0.0)
            logger.info(f"[TokenUsage] estimated={estimated}, max_input={max_input}, ratio={ratio:.1f}%")
            if estimated <= 0:
                return ""

            def _fmt_k(n: int) -> str:
                return f"{n / 1000:.1f}K" if n >= 1000 else str(n)

            return f" | {_fmt_k(estimated)}/{_fmt_k(max_input)} - {ratio:.1f}%"
        except Exception:
            logger.info("Failed to get context usage", exc_info=True)
            return ""

    # ── misc helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _extract_invoke_input(content: Any) -> str | None:
        if isinstance(content, list):
            content = "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
        return re.sub(r"\s+", " ", str(content or "").strip())[:100].strip() or None

    @staticmethod
    def _get_channel_id(request: Any) -> str | None:
        return (getattr(request, "channel_meta", {}) or {}).get("channel_id")
