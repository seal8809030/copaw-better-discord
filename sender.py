# -*- coding: utf-8 -*-
"""Send pipeline mixin: routing, table→image rendering, and native replies."""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import discord
from qwenpaw.schemas import ContentType, ImageContent, TextContent

from .content import CIRCLED_DIGITS
from .table_renderer import extract_tables, get_renderer

logger = logging.getLogger("qwenpaw.better_discord")


class SendMixin:
    """Message-send pipeline for the BetterDiscord channel.

    Intercepts text parts, renders markdown tables to images (replacing
    them with circled-digit markers ①, ②, …), routes slash-command
    follow-ups, and attempts native replies to the triggering message.
    """

    async def send(self, to_handle: str, text: str, meta: dict | None = None) -> None:
        # Route any text containing tables through the table→image pipeline,
        # even when streaming / native-reply paths bypass send_content_parts.
        if text and extract_tables(text):
            # Strip a bot_prefix that streaming may have prepended so the
            # pipeline re-adds it exactly once.
            prefix = (meta or {}).get("bot_prefix") or getattr(self, "bot_prefix", "") or ""
            if prefix and text.startswith(f"{prefix}  "):
                text = text[len(prefix) + 2:]
            await self.send_content_parts(
                to_handle,
                [TextContent(type=ContentType.TEXT, text=text)],
                meta or {},
            )
            return
        cid = (meta or {}).get("channel_id")
        if not cid:
            route = self._route_from_handle(to_handle)
            cid = route.get("channel_id") or None
        interaction = self._pending_slash.get(cid) if cid else None

        # ── Slash command → followup (exclude from native reply) ───────
        if interaction is not None and time.time() - self._slash_started.get(cid, 0) < 800:
            try:
                for chunk in self._chunk_text(text):
                    await interaction.followup.send(content=chunk)
                self._pending_slash.pop(cid, None)
                self._slash_started.pop(cid, None)
                return
            except Exception:
                logger.debug("followup.send failed, falling back", exc_info=True)
                self._pending_slash.pop(cid, None)
                self._slash_started.pop(cid, None)

        # ── Native reply to trigger message ────────────────────────────
        if self._is_final_reply and self._active_trigger_msg_id and cid:
            chunks = list(self._chunk_text(text))
            if chunks:
                replied = await self._try_reply(cid, self._active_trigger_msg_id, chunks[0])
                if replied:
                    self._is_final_reply = False
                    self._active_trigger_msg_id = None
                    # Send remaining chunks as normal channel messages
                    for chunk in chunks[1:]:
                        try:
                            ch = self._client.get_channel(int(cid))
                            if ch is None:
                                ch = await self._client.fetch_channel(int(cid))
                            await ch.send(chunk)
                        except Exception:
                            logger.warning("Failed to send follow-up chunk to channel %s", cid, exc_info=True)
                    return
                # _try_reply returned False → fall through to super()

        self._is_final_reply = False
        await super().send(to_handle, text, meta)

    # ── table temp cleanup ──────────────────────────────────────────────────

    @staticmethod
    def _cleanup_stale_table_temps(max_age_hours: int = 1) -> None:
        try:
            now = time.time()
            for d in Path(tempfile.gettempdir()).glob("bd_table_*"):
                if d.is_dir():
                    try:
                        if now - d.stat().st_mtime > max_age_hours * 3600:
                            for f in d.iterdir():
                                f.unlink(missing_ok=True)
                            d.rmdir()
                    except Exception:
                        pass
        except Exception:
            pass

    # ── send_content_parts with table → image ───────────────────────────────

    async def send_content_parts(self, to_handle: str, parts: list[Any],
                                 meta: dict[str, Any] | None = None) -> None:
        text_parts = [p.text for p in parts
                      if getattr(p, "type", None) == ContentType.TEXT and getattr(p, "text", "")]
        if not text_parts:
            return await super().send_content_parts(to_handle, parts, meta)

        all_text = "\n".join(text_parts)
        tables = extract_tables(all_text)
        if not tables:
            return await super().send_content_parts(to_handle, parts, meta)

        renderer = get_renderer()
        rendered_pngs: list[str] = []
        try:
            for table in tables:
                png = await renderer.render([table])
                if png:
                    rendered_pngs.append(png)
        except Exception:
            logger.warning("Table render failed", exc_info=True)
            return await super().send_content_parts(to_handle, parts, meta)
        if not rendered_pngs:
            return await super().send_content_parts(to_handle, parts, meta)

        # Replace each removed table with a circled-digit marker (①, ②, …).
        # Tables are in document order but replacement must go backwards to
        # keep offsets valid, so index by original document position.
        combined = all_text
        idx_by_start = {t.start: i for i, t in enumerate(tables)}
        for t in reversed(tables):
            doc_idx = idx_by_start[t.start]
            marker = CIRCLED_DIGITS[doc_idx] if doc_idx < len(CIRCLED_DIGITS) else f"[圖{doc_idx + 1}]"
            combined = combined[:t.start] + marker + combined[t.end:]
        combined = combined.strip()

        try:
            # Send the text (with markers) first, then each figure as a
            # caption (same circled digit) + image attachment.
            if combined:
                await super().send_content_parts(
                    to_handle,
                    [TextContent(type=ContentType.TEXT, text=combined)],
                    meta,
                )
            for idx, png in enumerate(rendered_pngs):
                marker = CIRCLED_DIGITS[idx] if idx < len(CIRCLED_DIGITS) else f"[圖{idx + 1}]"
                await self._send_figure(to_handle, marker, png, meta)
        finally:
            for png in rendered_pngs:
                renderer.cleanup_temp(png)

    async def _send_figure(self, to_handle: str, label: str, png_path: str,
                           meta: dict[str, Any] | None = None) -> None:
        """Send a rendered figure as a caption (label) + image attachment."""
        image_part = ImageContent(
            type=ContentType.IMAGE,
            image_url=f"file:///{png_path.replace(os.sep, '/')}",
        )
        try:
            target = await self._resolve_target(to_handle, meta)
            if target is None:
                raise RuntimeError("no target resolved")
            png_name = Path(png_path).name
            f = discord.File(png_path, filename=png_name)
            try:
                await target.send(content=f"📊 {label}", file=f)
            finally:
                # On Windows the file handle may linger after send(); close it
                # explicitly so cleanup_temp does not fail on PermissionError.
                try:
                    f.close()
                except Exception:
                    pass
        except Exception:
            logger.warning("Failed to send figure %s, falling back", label, exc_info=True)
            try:
                await super().send_content_parts(to_handle, [image_part], meta)
            except Exception:
                logger.warning("Failed to send figure fallback %s", label, exc_info=True)

    # ── native reply helper ─────────────────────────────────────────────────

    async def _try_reply(self, channel_id: str, message_id: str, text: str) -> bool:
        """Attempt a native Discord reply to *message_id*.

        Returns True on success; on any failure (message deleted, no
        permission, etc.) returns False so the caller can fall back to
        ``super().send()``.
        """
        try:
            ch = self._client.get_channel(int(channel_id))
            if ch is None:
                ch = await self._client.fetch_channel(int(channel_id))
            msg = await ch.fetch_message(int(message_id))
            await msg.reply(text)
            return True
        except discord.NotFound:
            logger.debug("Message %s not found for native reply", message_id)
            return False
        except discord.Forbidden:
            logger.debug("No permission to reply to message %s", message_id)
            return False
        except Exception:
            logger.debug("Native reply failed for %s, falling back", message_id, exc_info=True)
            return False

    # Internal state referenced by the mixin; initialized in channel.py.
    _pending_slash: dict[str, Any]
    _slash_started: dict[str, float]
    _is_final_reply: bool
    _active_trigger_msg_id: str | None
    _client: Any
