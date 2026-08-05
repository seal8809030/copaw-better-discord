# -*- coding: utf-8 -*-
"""Cron run-boundary hooks for the BetterDiscord channel.

These hooks hand the channel the *real* boundary of a cron run — the
start (PRE_EXECUTE) and the end (FINALLY) of ``Runtime.run()`` — so it
manages one independent thread per run, with no time-window heuristic:

* ``CronThreadBeginHook`` (PRE_EXECUTE): asks the BetterDiscord channel
  to create the anchor + thinking thread *before* the agent emits any
  event.  The anchor therefore appears immediately when the run starts,
  not after the agent's first message/tool event.
* ``CronThreadEndHook`` (FINALLY): asks the channel to flush the buffered
  final reply to the main channel and reset run state, so the next cron
  run starts completely fresh and never reuses this run's thread.

Both hooks are no-ops for non-cron requests and for workspaces without a
``better_discord`` channel.
"""
from __future__ import annotations

import logging

from qwenpaw.hooks.base import LifecycleHook
from qwenpaw.runtime.hooks import HookContext, HookResult
from qwenpaw.runtime.phases import Phase

logger = logging.getLogger("qwenpaw.plugin.better_discord.hooks")

CHANNEL_KEY = "better_discord"


def _cron_job_id(ctx: HookContext) -> str | None:
    """Return the cron job id for this request, or None if not cron-originated."""
    req_ctx = getattr(ctx.request, "request_context", None) or {}
    if isinstance(req_ctx, dict):
        return req_ctx.get("cron_job_id")
    get = getattr(req_ctx, "get", None)
    return get("cron_job_id") if get else None


async def _get_channel(ctx: HookContext):
    """Return the BetterDiscord channel instance for this workspace, or None."""
    workspace = getattr(ctx, "workspace", None)
    if workspace is None:
        return None
    channel_manager = getattr(workspace, "channel_manager", None)
    if channel_manager is None:
        return None
    try:
        return await channel_manager.get_channel(CHANNEL_KEY)
    except Exception:
        logger.debug("better_discord: get_channel failed", exc_info=True)
        return None


async def _job_name(ctx: HookContext, job_id: str) -> str:
    """Best-effort job display name; falls back to the job id."""
    try:
        cron_manager = getattr(ctx.workspace, "cron_manager", None)
        if cron_manager is not None:
            job = await cron_manager.get_job(job_id)
            if job is not None and getattr(job, "name", ""):
                return job.name
    except Exception:
        logger.debug("better_discord: cannot resolve job name", exc_info=True)
    return job_id


class CronThreadBeginHook(LifecycleHook):
    """Create the per-run thinking thread before the agent's first output."""

    phase = Phase.PRE_EXECUTE
    name = "better_discord_cron_thread_begin"
    priority = 5

    async def run(self, ctx: HookContext) -> HookResult:
        try:
            job_id = _cron_job_id(ctx)
            if not job_id:
                return HookResult()
            channel = await _get_channel(ctx)
            if channel is None:
                return HookResult()
            await channel.cron_run_begin(
                session_id=ctx.session_id,
                job_name=await _job_name(ctx, job_id),
            )
        except Exception:
            logger.warning(
                "better_discord: CronThreadBeginHook failed",
                exc_info=True,
            )
        return HookResult()


class CronThreadEndHook(LifecycleHook):
    """Flush the final reply and reset state when the run is fully done."""

    phase = Phase.FINALLY
    name = "better_discord_cron_thread_end"
    priority = 5

    async def run(self, ctx: HookContext) -> HookResult:
        try:
            job_id = _cron_job_id(ctx)
            if not job_id:
                return HookResult()
            channel = await _get_channel(ctx)
            if channel is None:
                return HookResult()
            await channel.cron_run_end(session_id=ctx.session_id)
        except Exception:
            logger.warning(
                "better_discord: CronThreadEndHook failed",
                exc_info=True,
            )
        return HookResult()


__all__ = ["CronThreadBeginHook", "CronThreadEndHook"]
