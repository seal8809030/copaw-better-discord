# -*- coding: utf-8 -*-
"""Offline regression tests for the cron-run lifecycle (one thread per run).

Run with:  python -m tests.test_cron_threads
(no network / no real Discord connection; the client is fully mocked)
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from types import SimpleNamespace

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))
sys.path.insert(0, str(PLUGIN_ROOT / ".."))

import discord  # noqa: E402
from qwenpaw.schemas import MessageType, RunStatus  # noqa: E402

# The plugin directory is "better-discord" (hyphen), which cannot be a plain
# import name.  Register it as a namespace package so relative imports inside
# the plugin (e.g. ``from .content import ...``) resolve correctly.
_pkg = types.ModuleType("better_discord")
_pkg.__path__ = [str(PLUGIN_ROOT)]
sys.modules["better_discord"] = _pkg

from better_discord.channel import BetterDiscordChannel  # noqa: E402

TARGET_CID = 1492462905415700570


class FakeThread:
    def __init__(self, tid: int):
        self.id = tid
        self.sent: list = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(id=self.id * 100 + 1)


class FakeAnchor:
    def __init__(self, aid: int, client: "FakeClient"):
        self.id = aid
        self.client = client
        self.thread = FakeThread(aid + 1)

    async def create_thread(self, **kwargs):
        self.thread.name = kwargs.get("name")
        self.client.channels[self.thread.id] = self.thread
        return self.thread


class FakeChannel:
    def __init__(self, cid: int, client: "FakeClient"):
        self.id = cid
        self.client = client
        self.sent: list = []
        self.last_anchor: FakeAnchor | None = None

    async def send(self, text: str | None = None, **kwargs):
        self.sent.append((text, kwargs))
        self.last_anchor = FakeAnchor(self.client.next_id(), self.client)
        return self.last_anchor


class FakeClient:
    def __init__(self):
        self.http = SimpleNamespace()
        self._events: list = []
        self._id_seq = 1000
        self.channels: dict[int, object] = {
            TARGET_CID: FakeChannel(TARGET_CID, self),
        }

    def next_id(self) -> int:
        self._id_seq += 1
        return self._id_seq

    def event(self, coro):
        """discord.Client.event decorator (we never dispatch these)."""
        self._events.append(coro)
        return coro

    def get_channel(self, cid):
        return self.channels.get(int(cid))

    async def fetch_channel(self, cid):
        return self.channels.get(int(cid))


def make_event(msg_type, content, status=RunStatus.Completed):
    return SimpleNamespace(
        object="message",
        status=status,
        type=msg_type,
        content=content,
        role="assistant",
        name="assistant",
    )


def build_channel():
    client = FakeClient()
    # The real CommandTree wants a fully-connected discord client; our fake
    # only exercises the send_event / thread lifecycle, so stub it out.
    _orig_tree = discord.app_commands.CommandTree
    discord.app_commands.CommandTree = lambda c: SimpleNamespace(  # type: ignore[assignment]
        add_command=lambda *a, **k: None,
    )
    try:
        ch = BetterDiscordChannel(
            process=SimpleNamespace(),
            enabled=True,
            token="fake-token",
            http_proxy="",
            http_proxy_auth="",
            bot_prefix="",
            client=client,
            workspace_dir=PLUGIN_ROOT,
        )
    finally:
        discord.app_commands.CommandTree = _orig_tree
    # Intercept the base-class send path (what cron_run_end flushes to) and
    # the embed builder so no real Discord objects are needed.
    main_sent: list = []

    async def fake_send_message_content(to_handle, event, meta):
        main_sent.append((to_handle, event, meta))

    ch.send_message_content = fake_send_message_content  # type: ignore[method-assign]
    ch.build_embed = lambda event: discord.Embed(title="tool")  # type: ignore[method-assign]
    return ch, client, main_sent


SESSION = f"discord:ch:{TARGET_CID}"


async def main() -> None:
    ch, client, main_sent = build_channel()

    # ---- Run 1 -------------------------------------------------------------
    await ch.cron_run_begin(session_id=SESSION, job_name="工作日通勤天氣預報（草屯/竹南）")
    assert ch._cron_active is True
    assert ch._cron_thread_id is not None, "thread must be created up front"
    target = client.channels[TARGET_CID]
    assert target.sent and "任務名稱 : 工作日通勤天氣預報（草屯/竹南）" in target.sent[0][0], target.sent
    first_thread_id = ch._cron_thread_id

    # Tool event -> thread (not main channel)
    await ch.send_event(
        user_id="u1",
        session_id=SESSION,
        event=make_event(MessageType.PLUGIN_CALL, '{"name":"get_weather","arguments":"{}","id":"c1"}'),
        meta={"message_id": None, "job_name": "工作日通勤天氣預報（草屯/竹南）"},
    )
    thread1 = client.channels[int(first_thread_id)]
    assert thread1.sent, "tool event should be sent into the thread"
    assert main_sent == [], "tool event must NOT reach the main channel"

    # Intermediate message -> buffered, NOT delivered
    await ch.send_event(
        user_id="u1",
        session_id=SESSION,
        event=make_event(MessageType.MESSAGE, "收到，執行兩條指令生成通勤卡片並發送到 Discord。"),
        meta={},
    )
    assert main_sent == [], "intermediate message must be buffered, not sent"

    # Second message (the real final reply) -> overwrites the buffer
    await ch.send_event(
        user_id="u1",
        session_id=SESSION,
        event=make_event(MessageType.MESSAGE, "搞定 ✅ 兩條指令都執行完畢，卡片已發送。"),
        meta={},
    )
    assert main_sent == [], "final message must still be buffered until run end"
    assert ch._cron_pending_message is not None
    assert ch._cron_pending_message[2].content == "搞定 ✅ 兩條指令都執行完畢，卡片已發送。"

    # Run ends -> only the final message is flushed to the main channel
    await ch.cron_run_end(session_id=SESSION)
    assert len(main_sent) == 1, f"exactly one main-channel message expected, got {len(main_sent)}"
    assert main_sent[0][1].content == "搞定 ✅ 兩條指令都執行完畢，卡片已發送。"
    assert ch._cron_active is False
    assert ch._cron_thread_id is None, "state must be reset after the run"
    assert ch._cron_pending_message is None

    # ---- Run 2 (independent) ------------------------------------------------
    await ch.cron_run_begin(session_id=SESSION, job_name="另外一個任務")
    assert ch._cron_thread_id is not None
    assert ch._cron_thread_id != first_thread_id, "a new run must get a NEW thread"
    assert ch._cron_pending_message is None
    target2 = client.channels[TARGET_CID]
    assert "任務名稱 : 另外一個任務" in target2.sent[-1][0]

    # Run 2 message is NOT affected by run 1's leftover
    await ch.send_event(
        user_id="u1",
        session_id=SESSION,
        event=make_event(MessageType.MESSAGE, "第二輪的最終回覆"),
        meta={},
    )
    await ch.cron_run_end(session_id=SESSION)
    assert len(main_sent) == 2
    assert main_sent[1][1].content == "第二輪的最終回覆"

    print("ALL CRON THREAD TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
