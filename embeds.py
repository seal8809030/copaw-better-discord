# -*- coding: utf-8 -*-
"""Embed builders: render tool calls / outputs / reasoning as Discord embeds."""
from __future__ import annotations

import json
import re
from typing import Any

import discord
from qwenpaw.schemas import MessageType

from .content import extract_text, parse_json, strip_think_tags, to_fields, tool_info, trunc

# Event types that represent tool/plugin/MCP activity.
CALL_TYPES = frozenset({
    MessageType.FUNCTION_CALL,
    MessageType.PLUGIN_CALL,
    MessageType.MCP_TOOL_CALL,
})
OUTPUT_TYPES = frozenset({
    MessageType.FUNCTION_CALL_OUTPUT,
    MessageType.PLUGIN_CALL_OUTPUT,
    MessageType.MCP_TOOL_CALL_OUTPUT,
})
TOOL_TYPES = CALL_TYPES | OUTPUT_TYPES


class EmbedMixin:
    """Builds Discord embeds from event payloads.

    Depends on instance colors (``color_call``, ``color_output``, …) and
    length limits (``max_field_len``, ``max_output_len``, ``max_call_arg_len``)
    which are defined on the concrete channel class.
    """

    def build_embed(self, event: Any) -> discord.Embed | None:
        msg_type = getattr(event, "type", None)
        content = getattr(event, "content", "")
        if msg_type in CALL_TYPES:
            return self._build_call_embed(content)
        if msg_type in OUTPUT_TYPES:
            return self._build_output_embed(content)
        if msg_type == MessageType.REASONING:
            return self._build_thinking_embed(content)
        return None

    def _build_call_embed(self, content: Any) -> discord.Embed:
        name, payload, _ = tool_info(content, is_output=False)
        embed = discord.Embed(title=f"⚡ {name or 'unknown'}", color=self.color_call)
        self._add_call_fields(embed, payload)
        return embed

    def _build_output_embed(self, content: Any) -> discord.Embed | None:
        name, payload, _ = tool_info(content, is_output=True)
        embed = discord.Embed(title=f"✅ {name or 'unknown'}", color=self.color_output)
        fields = to_fields(payload, max_val=self.max_field_len)
        if not fields:
            return None
        for k, v in fields.items():
            if len(fields) == 1 and len(v) > 100:
                embed.description = trunc(v, self.max_output_len)
            else:
                embed.add_field(name=k, value=trunc(v, self.max_field_len), inline=False)
        return embed

    def _build_thinking_embed(self, content: Any) -> discord.Embed | None:
        text = strip_think_tags(extract_text(content)).strip()
        if not text:
            return None
        orig_len = len(text)
        text = text[:self.max_output_len - 3] + "..." if orig_len > self.max_output_len else text
        text = re.sub(r"\n{3,}", "\n\n", text)
        embed = discord.Embed(title="💭 Thinking", color=self.color_thinking, description=text)
        if orig_len > self.max_output_len:
            embed.set_footer(text=f"truncated ({orig_len} chars)")
        return embed

    def build_fallback_text(self, event: Any) -> str:
        msg_type = getattr(event, "type", None)
        name, payload, _ = tool_info(getattr(event, "content", ""), is_output=msg_type in OUTPUT_TYPES)
        label = name or "unknown"
        text = extract_text(payload)
        if msg_type in CALL_TYPES:
            return f"⚡ **{label}**\n{trunc(text, self.max_call_arg_len)}"
        if msg_type in OUTPUT_TYPES:
            return f"✅ **{label}**\n{trunc(text, self.max_output_len)}"
        if msg_type == MessageType.REASONING:
            return f"💭 **thinking**\n{trunc(text, self.max_output_len)}"
        return ""

    def _add_call_fields(self, embed: discord.Embed, payload: Any) -> None:
        if payload is None:
            return
        if isinstance(payload, str):
            obj = parse_json(payload)
            if obj and isinstance(obj, dict):
                return self._add_call_fields(embed, obj)
            return embed.add_field(name="args", value=trunc(payload, self.max_field_len), inline=True)
        if isinstance(payload, (list, tuple)):
            texts = [str(getattr(i, "text", None) or (i.get("text") if isinstance(i, dict) else None) or "")
                     for i in payload]
            texts = [t for t in texts if t]
            if not texts:
                return
            if len(texts) == 1:
                obj = parse_json(texts[0])
                return self._add_call_fields(embed, obj) if obj and isinstance(obj, dict) else embed.add_field(name="args", value=trunc(texts[0], self.max_field_len), inline=True)
            return embed.add_field(name="args", value=trunc(json.dumps(texts, ensure_ascii=False), self.max_field_len), inline=True)
        if isinstance(payload, dict):
            if len(payload) > 10:
                return embed.add_field(name="args", value=trunc(json.dumps(payload, ensure_ascii=False, indent=2), self.max_field_len), inline=True)
            for k, v in payload.items():
                embed.add_field(name=k, value=trunc(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), self.max_field_len), inline=True)
        return
