# -*- coding: utf-8 -*-
"""Typing indicator mixin: periodic typing events while the bot is working."""
from __future__ import annotations

import asyncio
from typing import Any

import discord


class TypingMixin:
    """Provides Discord typing indicators for a channel implementation."""

    typing_interval: float = 8.0

    async def _typing_loop(self, channel_id: str) -> None:
        route = discord.http.Route("POST", "/channels/{channel_id}/typing", channel_id=int(channel_id))
        try:
            while True:
                try:
                    await self._client.http.request(route)
                except Exception:
                    pass
                await asyncio.sleep(self.typing_interval)
        except asyncio.CancelledError:
            pass

    def _start_typing(self, channel_id: str) -> None:
        if not channel_id:
            return
        existing = self._typing_tasks.get(channel_id)
        if existing and not existing.done():
            return
        self._typing_tasks[channel_id] = asyncio.create_task(self._typing_loop(channel_id))

    def _stop_typing(self, channel_id: str | None) -> None:
        if not channel_id:
            return
        task = self._typing_tasks.pop(channel_id, None)
        if task and not task.done():
            task.cancel()

    # Internal state; initialized per-instance in channel.py's __init__.
    _typing_tasks: dict[str, Any]
