# -*- coding: utf-8 -*-
"""Offline regression tests for the cron run-boundary hooks.

Run with:  python -m tests.test_cron_hooks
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

_pkg = types.ModuleType("better_discord")
_pkg.__path__ = [str(PLUGIN_ROOT)]
sys.modules["better_discord"] = _pkg

from qwenpaw.runtime.hooks import HookContext, HookResult  # noqa: E402
from qwenpaw.runtime.phases import Phase  # noqa: E402

from better_discord.cron_thread_hooks import (  # noqa: E402
    CronThreadBeginHook,
    CronThreadEndHook,
)


class FakeChannel:
    def __init__(self):
        self.begins: list = []
        self.ends: list = []

    async def cron_run_begin(self, *, session_id: str, job_name: str):
        self.begins.append((session_id, job_name))

    async def cron_run_end(self, *, session_id: str):
        self.ends.append(session_id)


class FakeJob:
    name = "工作日通勤天氣預報（草屯/竹南）"


class FakeCronManager:
    async def get_job(self, job_id):
        return FakeJob()


class FakeChannelManager:
    def __init__(self, channel):
        self._channel = channel

    async def get_channel(self, key):
        return self._channel if key == "better_discord" else None


class FakeWorkspace:
    def __init__(self, channel):
        self.channel_manager = FakeChannelManager(channel)
        self.cron_manager = FakeCronManager()


def make_ctx(cron_job_id=None, has_channel=True):
    req = SimpleNamespace(request_context={"cron_job_id": cron_job_id} if cron_job_id else {})
    channel = FakeChannel() if has_channel else None
    ws = FakeWorkspace(channel)
    ctx = HookContext(
        request=req,
        session_id="discord:ch:123",
        agent_id="default",
        root_session_id="discord:ch:123",
        root_agent_id="default",
        workspace_dir=None,
        workspace=ws,
        app_services=None,
    )
    return ctx, channel


async def main() -> None:
    begin = CronThreadBeginHook()
    end = CronThreadEndHook()
    assert begin.phase == Phase.PRE_EXECUTE, begin.phase
    assert end.phase == Phase.FINALLY, end.phase

    # Non-cron request -> both hooks are no-ops.
    ctx, channel = make_ctx(cron_job_id=None)
    r = await begin.run(ctx)
    assert r.action.value == "continue"
    assert channel.begins == []

    # Cron request -> begin hook calls cron_run_begin with resolved job name.
    ctx, channel = make_ctx(cron_job_id="job-123")
    r = await begin.run(ctx)
    assert channel.begins == [("discord:ch:123", "工作日通勤天氣預報（草屯/竹南）")]

    # End hook calls cron_run_end.
    r = await end.run(ctx)
    assert channel.ends == ["discord:ch:123"]

    # No better_discord channel -> no-op, no exception.
    ctx2, _ = make_ctx(cron_job_id="job-123", has_channel=False)
    r = await begin.run(ctx2)
    assert r.action.value == "continue"

    print("ALL CRON HOOK TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
