# -*- coding: utf-8 -*-
"""Enhanced Discord channel for QwenPaw.

Adds embed cards, lazy thinking threads, typing indicators, LLM-based
thread renaming, table → image rendering, and dynamic slash-command
registration over the built-in DiscordChannel.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time as _time
from pathlib import Path
from typing import Any

import discord
from qwenpaw.schemas import (
    ContentType,
    ImageContent,
    MessageType,
    TextContent,
)

from qwenpaw.app.channels.base import OnReplySent, ProcessHandler
from qwenpaw.app.channels.discord_.channel import DiscordChannel
from .table_renderer import extract_tables, get_renderer

logger = logging.getLogger("qwenpaw.better_discord")

__version__ = "25.2.1"

_CALL_TYPES = frozenset({
    MessageType.FUNCTION_CALL,
    MessageType.PLUGIN_CALL,
    MessageType.MCP_TOOL_CALL,
})
_OUTPUT_TYPES = frozenset({
    MessageType.FUNCTION_CALL_OUTPUT,
    MessageType.PLUGIN_CALL_OUTPUT,
    MessageType.MCP_TOOL_CALL_OUTPUT,
})
_TOOL_TYPES = _CALL_TYPES | _OUTPUT_TYPES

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

# 帶外圈的數字符號，用於表格→圖片替換位置的標記
_CIRCLED_DIGITS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"



# ── content helpers ─────────────────────────────────────────────────────────

def _extract_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = [str(getattr(i, "text", None) or (i.get("text") if isinstance(i, dict) else None) or "")
                 for i in value]
        return "\n".join(p for p in parts if p)
    t = getattr(value, "text", None)
    if isinstance(value, dict):
        t = t or value.get("text")
    return str(t) if t else str(value)


_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def _strip_think_tags(text: str) -> str:
    """移除 <think>...</think> 標籤，只保留標籤外的可見文字。"""
    if not text:
        return text
    return _THINK_RE.sub("", text).strip()


def _unwrap(data: Any) -> dict | None:
    if isinstance(data, dict):
        inner = data.get("data", data)
        return inner if isinstance(inner, dict) else None
    if isinstance(data, (list, tuple)):
        for item in data:
            d = getattr(item, "data", None)
            if isinstance(d, dict):
                return d
            if isinstance(item, dict) and isinstance(item.get("data"), dict):
                return item["data"]
        if len(data) == 1:
            item = data[0]
            t = getattr(item, "text", None)
            if isinstance(item, dict):
                t = t or item.get("text")
            if t:
                try:
                    parsed = json.loads(str(t))
                    if isinstance(parsed, dict):
                        return parsed
                except (json.JSONDecodeError, TypeError):
                    pass
        return None
    try:
        parsed = json.loads(str(data))
        if isinstance(parsed, dict):
            return parsed.get("data", parsed)
        if isinstance(parsed, list) and len(parsed) == 1:
            item = parsed[0]
            if isinstance(item, dict) and "text" in item:
                try:
                    return json.loads(item["text"])
                except (json.JSONDecodeError, TypeError):
                    pass
    except (json.JSONDecodeError, TypeError):
        pass
    return None


def _tool_info(content: Any, *, is_output: bool) -> tuple[str | None, Any, str | None]:
    data = _unwrap(content)
    if not data:
        return None, None, None
    name, call_id = data.get("name"), data.get("call_id")
    payload = data.get("output") if (is_output and data.get("output") is not None) else data.get("arguments")
    if name or call_id:
        return name, payload, call_id
    if is_output:
        return None, data, None
    return None, None, None


# ── formatting helpers ──────────────────────────────────────────────────────

def _trunc(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _parse_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        body = lines[1:-1] if lines[-1].strip() == "```" else lines[1:]
        text = "\n".join(body).strip()
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None


def _to_fields(payload: Any, max_val: int = 900) -> dict[str, str] | None:
    if payload is None:
        return None
    if isinstance(payload, str):
        obj = _parse_json(payload)
        return {"result": payload} if obj is None else _to_fields(obj, max_val)
    if isinstance(payload, (list, tuple)):
        texts = [str(getattr(i, "text", None) or (i.get("text") if isinstance(i, dict) else None) or "")
                 for i in payload]
        texts = [t for t in texts if t]
        if not texts:
            return None
        if len(texts) == 1:
            obj = _parse_json(texts[0])
            return {"result": texts[0]} if obj is None else _to_fields(obj, max_val)
        return {"result": "\n".join(texts)}
    if isinstance(payload, dict):
        if not payload:
            return None
        if len(payload) > 30:
            return {"result": json.dumps(payload, ensure_ascii=False, indent=2)}
        return {
            k: _trunc(
                json.dumps(v, ensure_ascii=False, indent=2) if isinstance(v, (dict, list)) else str(v),
                max_val,
            )
            for k, v in payload.items()
        }
    return {"result": str(payload)}


def _chunk_text(text: str, limit: int = 1900) -> list[str]:
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        if len(current) + len(line) + 1 <= limit:
            current = (current + "\n" + line) if current else line
        else:
            if current:
                chunks.append(current)
            if len(line) <= limit:
                current = line
            else:
                while len(line) > limit:
                    chunks.append(line[:limit])
                    line = line[limit:]
                current = line
    if current:
        chunks.append(current)
    return chunks


def _strip_md_images(text: str) -> str:
    return re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)


def _strip_xml(text: str) -> str:
    if "<" not in text:
        return text
    text = _strip_md_images(text)
    text = re.sub(r"<(?:thinking|search)[^>]*>.*?</(?:thinking|search)>", "", text, flags=re.DOTALL)
    text = re.sub(r"<(?:results|result|source|evidence|snippet)[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"</(?:results|result|source|evidence|snippet)>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<question>(.*?)</question>", r"Q: \1", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<answer>(.*?)</answer>", r"A: \1", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"</?[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _safe(text: str, max_len: int = 1800) -> str:
    text = _strip_xml(text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:max_len] + "\n… (truncated)" if len(text) > max_len else text



# ── main class ──────────────────────────────────────────────────────────────

class BetterDiscordChannel(DiscordChannel):
    """Enhanced Discord channel with embed cards, typing indicator, and thread management."""

    channel = "better_discord"  # Plugin channel key (built-in "discord" is reserved)

    # ── defaults ────────────────────────────────────────────────────────────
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
        # ── [CHANGE 1] native reply tracking ────────────────────────────
        self._active_trigger_msg_id: str | None = None
        self._is_final_reply: bool = False
        # ── slash command tracking ──────────────────────────────────────
        self._pending_slash: dict[str, discord.Interaction] = {}
        self._slash_started: dict[str, float] = {}

        logger.info("BetterDiscord v%s initialized", __version__)
        self._cleanup_stale_table_temps()

        if self.enabled and self._client is not None:
            self._cmd_tree = discord.app_commands.CommandTree(self._client)

            @self._client.event
            async def on_interaction(interaction: discord.Interaction) -> None:
                await self._cmd_tree.interaction(interaction)

            @self._client.event
            async def on_ready() -> None:
                try:
                    self._register_slash_commands()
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
        _s = lambda k: (c.get(k) or "").strip()
        return cls(
            process=process,
            enabled=bool(c.get("enabled", False)),
            token=_s("bot_token"),
            http_proxy=_s("http_proxy"),
            http_proxy_auth=_s("http_proxy_auth"),
            bot_prefix=_s("bot_prefix"),
            on_reply_sent=on_reply_sent,
            show_tool_details=show_tool_details,
            filter_tool_messages=filter_tool_messages,
            filter_thinking=filter_thinking,
            dm_policy=c.get("dm_policy") or "open",
            group_policy=c.get("group_policy") or "open",
            allow_from=c.get("allow_from") or [],
            deny_message=_s("deny_message"),
            require_mention=c.get("require_mention", False),
            accept_bot_messages=c.get("accept_bot_messages", False),
        )

    # ── [CHANGE 6] send with slash followup + native reply routing ──────────

    async def send(self, to_handle: str, text: str, meta: dict | None = None) -> None:
        # ── [FIX v25.2.1] 表格 → 圖片：streaming / native-reply 路徑會繞過
        #    send_content_parts（DiscordChannel.on_streaming_end 直接 self.send），
        #    導致表格永遠不會被渲染成圖片。這裡在 send() 最前面攔截。
        if text and extract_tables(text):
            # 若 text 已含 bot_prefix（streaming 的 _build_stream_display_text 加的），
            # 先剝離，讓 send_content_parts 內部再統一加一次，避免雙重前綴。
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
        if interaction is not None and _time.time() - self._slash_started.get(cid, 0) < 800:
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
            now = _time.time()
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

        # 在被移除的表格位置插入帶外圈的數字符號（①、②、③…）
        # 注意：tables 依文件順序，但替換必須從後往前做才不會位移，
        # 因此編號取文件順序 index，替換順序則反轉。
        combined = all_text
        idx_by_start = {t.start: i for i, t in enumerate(tables)}
        for t in reversed(tables):
            doc_idx = idx_by_start[t.start]
            marker = _CIRCLED_DIGITS[doc_idx] if doc_idx < len(_CIRCLED_DIGITS) else f"[圖{doc_idx + 1}]"
            combined = combined[:t.start] + marker + combined[t.end:]
        combined = combined.strip()

        try:
            # 先送出文字（含 ① 標記），再依序送出「①/② 標籤 + 圖片」
            # [FIX v25.2.2] 圖的跟隨文字描述改用帶外圈數字（與正文標記一致），
            # 不再用「圖N」。
            if combined:
                await super().send_content_parts(
                    to_handle,
                    [TextContent(type=ContentType.TEXT, text=combined)],
                    meta,
                )
            for idx, png in enumerate(rendered_pngs):
                marker = _CIRCLED_DIGITS[idx] if idx < len(_CIRCLED_DIGITS) else f"[圖{idx + 1}]"
                await self._send_figure(to_handle, marker, png, meta)
        finally:
            for png in rendered_pngs:
                renderer.cleanup_temp(png)

    async def _send_figure(self, to_handle: str, label: str, png_path: str,
                           meta: dict[str, Any] | None = None) -> None:
        """Send a rendered figure with its label (caption + image).

        label 為帶外圈的數字符號（①、②…）或 fallback 的 [圖N]，與正文標記對應。
        """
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
                # Windows 上 send 完成後檔案 handle 可能仍未釋放，
                # 主動關閉避免 cleanup_temp 因 PermissionError 失敗而殘留 temp。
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

    # ── lifecycle hooks ─────────────────────────────────────────────────────

    async def _before_consume_process(self, request: Any) -> None:
        await super()._before_consume_process(request)
        cid = self._get_channel_id(request)
        if cid:
            self._active_channel_id = cid
            self._start_typing(cid)
        # ── [CHANGE 2] capture trigger message_id for native reply ─────
        meta = getattr(request, "channel_meta", {}) or {}
        mid = meta.get("message_id")
        if mid:
            self._active_trigger_msg_id = str(mid)
        for msg in reversed(getattr(request, "input", None) or []):
            if getattr(msg, "role", None) == "user":
                self._active_user_text = _extract_text(getattr(msg, "content", ""))
                break

    async def _on_process_completed(self, request: Any, to_handle: str, send_meta: dict[str, Any]) -> None:
        self._stop_typing(self._active_channel_id)
        # Capture values before they are cleared
        _cid = self._active_channel_id
        _reply = self._active_reply_text or ""
        _user = self._active_user_text or ""
        _tid = self._active_thread_id
        # Rename thinking thread with LLM-generated title
        if _tid and (_user or _reply):
            asyncio.create_task(self._rename_thread(_tid, _user, _reply))
        self._active_thread_id = self._active_channel_id = None
        self._active_user_text = self._active_reply_text = None
        # ── [CHANGE 3a] reset native reply state ───────────────────────
        self._active_trigger_msg_id = None
        self._is_final_reply = False
        cid = self._get_channel_id(request)
        if cid:
            self._pending_slash.pop(cid, None)
            self._slash_started.pop(cid, None)
        await super()._on_process_completed(request, to_handle, send_meta)

    async def _on_consume_error(self, request: Any, to_handle: str, err_text: str) -> None:
        self._stop_typing(self._active_channel_id)
        self._active_thread_id = self._active_channel_id = None
        self._active_user_text = self._active_reply_text = None
        # ── [CHANGE 3b] reset native reply state ───────────────────────
        self._active_trigger_msg_id = None
        self._is_final_reply = False
        cid = self._get_channel_id(request)
        if cid:
            self._pending_slash.pop(cid, None)
            self._slash_started.pop(cid, None)
        await super()._on_consume_error(request, to_handle, err_text)

    # ── typing indicator ────────────────────────────────────────────────────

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

    # ── [CHANGE 4] native reply helper ──────────────────────────────────────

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

    # ── [CHANGE 5] event interception with is_final_reply injection ─────────

    async def on_streaming_end(self, request: Any, to_handle: str, event: Any,
                               send_meta: dict[str, Any], stream_type: str,
                               accumulated_text: str = "") -> None:
        # [FIX v25.2.1] streaming 結束時若最終文字含表格，改走表格渲染路徑。
        # 否則短文字會直接 edit placeholder（繞過 send() 攔截），表格不會變圖片。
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
            text = _extract_text(event_content)
            if text:
                self._active_reply_text = text
            # ── inject is_final_reply flag for send() ──────────────────
            self._is_final_reply = True
            return await super().on_event_message_completed(request, to_handle, event, send_meta)

        if msg_type not in _TOOL_TYPES and msg_type != MessageType.REASONING:
            return await super().on_event_message_completed(request, to_handle, event, send_meta)

        thread_id = await self._ensure_thread(request)
        if not thread_id:
            return await super().on_event_message_completed(request, to_handle, event, send_meta)

        embed = self._build_embed(event)
        if embed:
            await self._send_to_thread(thread_id, embed=embed)
        else:
            text = self._build_fallback_text(event)
            if text:
                await self._send_to_thread(thread_id, text=text)
            else:
                await super().on_event_message_completed(request, to_handle, event, send_meta)

    # ── thread management ───────────────────────────────────────────────────

    async def _ensure_thread(self, request: Any) -> str | None:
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

    async def _send_to_thread(self, thread_id: str, *, embed: discord.Embed | None = None,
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

    async def _generate_thread_title(self, user_text: str, reply_text: str) -> str | None:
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
        raw = _extract_text(content)
        # 先移除 <think> 標籤再提取標題
        title = re.sub(r"[\n\"'*`]", " ", _strip_think_tags(raw)).strip()[:50] or None
        logger.info("Generated thread title: %s", title)
        return title

    async def _schedule_thread_title(self, cid: str, mid: str, user_text: str, reply_text: str) -> None:
        title = await self._generate_thread_title(user_text, reply_text)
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

    def _extract_invoke_input(self, content: Any) -> str | None:
        if isinstance(content, list):
            content = "".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
        return re.sub(r"\s+", " ", str(content or "").strip())[:100].strip() or None

    async def _rename_thread(self, thread_id: str, user_text: str, reply_text: str) -> str | None:
        """Rename thread and return the final name, or None on failure."""
        title = await self._generate_thread_title(user_text, reply_text)
        if not title:
            return None
        # 加上 context token 使用量標示
        usage_suffix = await self._get_context_usage_str()
        final_name = f"{title}{usage_suffix}" if usage_suffix else title
        # Discord thread 名稱上限 100 字元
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


    async def _get_context_usage_str(self) -> str:
        """取得當前 context token 使用量字串。

        Returns:
            " | 12.9K/128K - 9.8%" 或空字串（無法取得時）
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
            # 取得 max_input_length (window size)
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

    # ── slash command registration ──────────────────────────────────────────

    def _register_slash_commands(self) -> None:
        tree = self._cmd_tree
        tree.clear_commands(guild=None)
        _seen: set[str] = set()

        def _handler(cmd_name: str):
            async def h(interaction: discord.Interaction, args: str = "") -> None:
                text = f"/{cmd_name} {args}".strip() if args else f"/{cmd_name}"
                await self._dispatch_slash(interaction, text)
            h.__name__ = f"_cmd_{cmd_name.replace('-', '_')}"
            return h

        def _register(name: str, description: str) -> None:
            if name in _seen:
                return
            _seen.add(name)
            tree.command(name=name, description=description)(_handler(name))

        # 1. Daemon commands
        try:
            from qwenpaw.app.runner.daemon_commands import DAEMON_SHORT_ALIASES
            for _alias, sub in DAEMON_SHORT_ALIASES.items():
                if sub == "logs":
                    if sub in _seen:
                        continue
                    _seen.add(sub)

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
            from qwenpaw.app.runner.control_commands import _COMMAND_REGISTRY
            for cmd_name in _COMMAND_REGISTRY:
                _register(cmd_name.lstrip("/"), f"Execute /{cmd_name.lstrip('/')}")
        except Exception as e:
            logger.warning("Control slash commands: %s", e)

        # 3. Conversation commands
        try:
            from qwenpaw.agents.command_handler import CommandHandler
            for cmd in sorted(CommandHandler.SYSTEM_COMMANDS):
                if cmd not in _seen:
                    _seen.add(cmd)
                    tree.command(name=cmd, description=f"Execute /{cmd}")(_handler(cmd))
        except Exception as e:
            logger.warning("Conversation slash commands: %s", e)

        logger.info("Slash commands registered (%d): %s", len(_seen), sorted(_seen))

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
            },
        }

        if self._enqueue:
            cid = native["meta"]["channel_id"]
            self._pending_slash[cid] = interaction
            self._slash_started[cid] = _time.time()
            self._enqueue(native)
        else:
            logger.warning("Slash cmd _enqueue not ready")
            try:
                await interaction.edit_original_response(content="Bot queue not ready, try again shortly.")
            except Exception:
                pass

    # ── embed builders ──────────────────────────────────────────────────────

    def _build_embed(self, event: Any) -> discord.Embed | None:
        msg_type = getattr(event, "type", None)
        content = getattr(event, "content", "")
        if msg_type in _CALL_TYPES:
            return self._build_call_embed(content)
        if msg_type in _OUTPUT_TYPES:
            return self._build_output_embed(content)
        if msg_type == MessageType.REASONING:
            return self._build_thinking_embed(content)
        return None

    def _build_call_embed(self, content: Any) -> discord.Embed:
        name, payload, _ = _tool_info(content, is_output=False)
        embed = discord.Embed(title=f"⚡ {name or 'unknown'}", color=self.color_call)
        self._add_call_fields(embed, payload)
        return embed

    def _build_output_embed(self, content: Any) -> discord.Embed | None:
        name, payload, _ = _tool_info(content, is_output=True)
        embed = discord.Embed(title=f"✅ {name or 'unknown'}", color=self.color_output)
        fields = _to_fields(payload, max_val=self.max_field_len)
        if not fields:
            return None
        for k, v in fields.items():
            if len(fields) == 1 and len(v) > 100:
                embed.description = _trunc(v, self.max_output_len)
            else:
                embed.add_field(name=k, value=_trunc(v, self.max_field_len), inline=False)
        return embed

    def _build_thinking_embed(self, content: Any) -> discord.Embed | None:
        text = _strip_think_tags(_extract_text(content)).strip()
        if not text:
            return None
        orig_len = len(text)
        text = text[:self.max_output_len - 3] + "..." if orig_len > self.max_output_len else text
        text = re.sub(r"\n{3,}", "\n\n", text)
        embed = discord.Embed(title="💭 Thinking", color=self.color_thinking, description=text)
        if orig_len > self.max_output_len:
            embed.set_footer(text=f"truncated ({orig_len} chars)")
        return embed

    def _build_fallback_text(self, event: Any) -> str:
        msg_type = getattr(event, "type", None)
        name, payload, _ = _tool_info(getattr(event, "content", ""), is_output=msg_type in _OUTPUT_TYPES)
        label = name or "unknown"
        text = _extract_text(payload)
        if msg_type in _CALL_TYPES:
            return f"⚡ **{label}**\n{_trunc(text, self.max_call_arg_len)}"
        if msg_type in _OUTPUT_TYPES:
            return f"✅ **{label}**\n{_trunc(text, self.max_output_len)}"
        if msg_type == MessageType.REASONING:
            return f"💭 **thinking**\n{_trunc(text, self.max_output_len)}"
        return ""

    def _add_call_fields(self, embed: discord.Embed, payload: Any) -> None:
        if payload is None:
            return
        if isinstance(payload, str):
            obj = _parse_json(payload)
            if obj and isinstance(obj, dict):
                return self._add_call_fields(embed, obj)
            return embed.add_field(name="args", value=_trunc(payload, self.max_field_len), inline=True)
        if isinstance(payload, (list, tuple)):
            texts = [str(getattr(i, "text", None) or (i.get("text") if isinstance(i, dict) else None) or "")
                     for i in payload]
            texts = [t for t in texts if t]
            if not texts:
                return
            if len(texts) == 1:
                obj = _parse_json(texts[0])
                return self._add_call_fields(embed, obj) if obj and isinstance(obj, dict) else embed.add_field(name="args", value=_trunc(texts[0], self.max_field_len), inline=True)
            return embed.add_field(name="args", value=_trunc(json.dumps(texts, ensure_ascii=False), self.max_field_len), inline=True)
        if isinstance(payload, dict):
            if len(payload) > 10:
                return embed.add_field(name="args", value=_trunc(json.dumps(payload, ensure_ascii=False, indent=2), self.max_field_len), inline=True)
            for k, v in payload.items():
                embed.add_field(name=k, value=_trunc(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), self.max_field_len), inline=True)
        return

    @staticmethod
    def _get_channel_id(request: Any) -> str | None:
        return (getattr(request, "channel_meta", {}) or {}).get("channel_id")
