# -*- coding: utf-8 -*-
"""Thinking-thread management: create threads, route events, LLM-based naming."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import discord

from .content import extract_text, strip_think_tags

logger = logging.getLogger("qwenpaw.better_discord")

_TITLE_PROMPT = (
    "Based on the following conversation, generate a concise thread title.\n"
    "Rules:\n"
    "1. Detect the primary language used and use the same language.\n"
    "2. CRITICAL for Chinese: Distinguish Traditional (正體中文) from "
    "Simplified (简体中文). Default to Traditional when ambiguous.\n"
    "3. Keep it brief (4–15 characters/words).\n"
    "4. No punctuation, quotes, or explanations — ONLY the title.\n\n"
    "User: {user_text}\n"
    "Assistant: {reply_text}"
)


class ThreadMixin:
    """Lazy thinking threads + LLM-generated thread titles."""

    thread_name: str = "💬 thinking..."
    thread_auto_archive: int = 1440

    async def ensure_thread(self, request: Any) -> str | None:
        if self._active_thread_id:
            return self._active_thread_id
        meta = getattr(request, "channel_meta", {}) or {}
        cid, mid = meta.get("channel_id"), meta.get("message_id")
        if not cid or not mid:
            return None
        try:
            channel = self._client.get_channel(int(cid)) or await self._client.fetch_channel(int(cid))
            msg = await channel.fetch_message(int(mid))
            thread = await msg.create_thread(name=self.thread_name, auto_archive_duration=self.thread_auto_archive)
            self._active_thread_id = str(thread.id)
            return self._active_thread_id
        except Exception:
            logger.warning("Failed to create thread in channel %s", cid, exc_info=True)
            return None

    async def send_to_thread(self, thread_id: str, *, embed: discord.Embed | None = None,
                             text: str = "") -> None:
        try:
            target = self._client.get_channel(int(thread_id)) or await self._client.fetch_channel(int(thread_id))
            if embed:
                await target.send(embed=embed)
            else:
                for i in range(0, len(text), 2000):
                    await target.send(text[i:i + 2000])
        except Exception:
            logger.warning("Failed to send to thread %s", thread_id, exc_info=True)

    async def generate_thread_title(self, user_text: str, reply_text: str) -> str | None:
        try:
            from qwenpaw.providers.provider_manager import ProviderManager
            model = ProviderManager.get_active_chat_model()
        except Exception:
            return None
        prompt = _TITLE_PROMPT.format(user_text=user_text[:300], reply_text=reply_text[:400])
        orig = getattr(model, "stream", None)
        try:
            from agentscope.message import UserMsg
            model.stream = False
            resp = await model([UserMsg(name="user", content=prompt)])
        except Exception:
            logger.warning("Thread title generation failed", exc_info=True)
            return None
        finally:
            if orig is not None:
                model.stream = orig
        content = resp.get("content") if hasattr(resp, "get") else getattr(resp, "content", "")
        raw = extract_text(content)
        title = re.sub(r"[\n\"'*`]", " ", strip_think_tags(raw)).strip()[:50] or None
        logger.info("Generated thread title: %s", title)
        return title

    async def schedule_thread_title(self, cid: str, mid: str, user_text: str, reply_text: str) -> None:
        title = await self.generate_thread_title(user_text, reply_text)
        if not title:
            return
        try:
            channel = self._client.get_channel(int(cid)) or await self._client.fetch_channel(int(cid))
            msg = await channel.fetch_message(int(mid))
            thread = msg.thread
            if not thread:
                thread = await msg.create_thread(name=title, auto_archive_duration=self.thread_auto_archive)
            else:
                await thread.edit(name=title)
            logger.info("Thread title → %s", title)
        except Exception:
            logger.debug("Failed to set thread title in channel %s", cid, exc_info=True)

    async def rename_thread(self, thread_id: str, user_text: str, reply_text: str) -> str | None:
        """Rename thread and return the final name, or None on failure."""
        title = await self.generate_thread_title(user_text, reply_text)
        if not title:
            return None
        # Append context-token usage, e.g. " | 12.9K/128K - 9.8%"
        usage_suffix = await self.get_context_usage_str()
        final_name = f"{title}{usage_suffix}" if usage_suffix else title
        # Discord thread names are capped at 100 characters.
        if len(final_name) > 100:
            max_title = 100 - len(usage_suffix) - 3 if usage_suffix else 100
            title = title[:max_title]
            final_name = f"{title}{usage_suffix}" if usage_suffix else title
        try:
            await self._client.http.request(
                discord.http.Route("PATCH", "/channels/{channel_id}", channel_id=int(thread_id)),
                json={"name": final_name},
            )
            logger.info("Thread %s → %s", thread_id, final_name)
            return final_name
        except Exception:
            logger.warning("Failed to rename thread %s", thread_id, exc_info=True)
            return None

    # Internal state; initialized per-instance in channel.py's __init__.
    _active_thread_id: str | None = None
