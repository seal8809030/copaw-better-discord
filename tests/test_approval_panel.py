# -*- coding: utf-8 -*-
"""Unit tests for the interactive approval panel (approval_panel.py).

Mocks ApprovalService (get_request / resolve_request / list queries) to
verify panel building, Approve Pattern visibility, permission checks, and
action routing.  No network or Discord gateway involved.
"""
import asyncio
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parents[1]

_pkg = types.ModuleType("better_discord")
_pkg.__path__ = [str(PLUGIN_DIR)]
sys.modules["better_discord"] = _pkg

from better_discord.approval_panel import (  # noqa: E402
    APPROVE_ID,
    APPROVE_PATTERN_ID,
    CANCEL_ID,
    DENY_ID,
    PANEL_PREFIX,
    SELECT_ID,
    ApprovalPanelMixin,
)


def _run(coro):
    return asyncio.run(coro)


def _pending(
    rid,
    *,
    tool="bash",
    severity="medium",
    user_id=1,
    agent_id="test-agent",
    findings=2,
    session="sess-1",
    root="root-1",
    generalized=False,
    extra=None,
):
    display = {
        "tool_name": tool,
        "tool_source": "rule",
        "exact_target": f"{tool}(ls)",
        "similar_target": f"{tool}(ls *)",
        "is_generalized": generalized,
    }
    return SimpleNamespace(
        request_id=rid,
        session_id=session,
        root_session_id=root,
        owner_agent_id=agent_id,
        user_id=str(user_id),
        channel="better_discord",
        agent_id=agent_id,
        tool_name=tool,
        created_at=time.time() - 10,
        findings_count=findings,
        severity=severity,
        result_summary=f"- [medium] something about {tool}",
        extra=dict(extra or {"display": display}),
    )


class FakeService:
    def __init__(self, pending_list=None):
        self.pending = {p.request_id: p for p in (pending_list or [])}
        self.resolved = []

    async def get_all_pending_by_agent(self, agent_id):
        return [p for p in self.pending.values() if p.agent_id == agent_id]

    async def get_pending_by_root_session(self, root):
        return [p for p in self.pending.values() if p.root_session_id == root]

    async def get_request(self, request_id):
        return self.pending.get(request_id)

    async def resolve_request(self, request_id, decision, scope=None):
        p = self.pending.pop(request_id, None)
        if p is None:
            return None
        self.resolved.append((request_id, decision.value, scope))
        return p


class FakeResponse:
    def __init__(self):
        self.done = False
        self.edited = None
        self.sent = None
        self.followups = []

    async def defer(self, **kwargs):
        self.done = True

    def is_done(self):
        return self.done

    async def edit_original_response(self, **kwargs):
        self.edited = kwargs

    async def send_message(self, **kwargs):
        self.sent = kwargs

    async def send(self, **kwargs):
        self.sent = kwargs


class FakeInteraction:
    def __init__(self, user_id=1, channel_id=100, guild_id=200, data=None):
        self._uid = user_id
        self.channel_id = channel_id
        self.guild_id = guild_id
        self._data = data or {}
        self.response = FakeResponse()
        self.user = SimpleNamespace(
            id=user_id,
            display_name=f"user{user_id}",
            guild_permissions=SimpleNamespace(administrator=False),
        )
        self.guild = SimpleNamespace(owner=SimpleNamespace(id=999))

    @property
    def data(self):
        return self._data

    async def edit_original_response(self, **kwargs):
        self.response.edited = kwargs


class FakeChannel(ApprovalPanelMixin):
    _workspace = SimpleNamespace(config=SimpleNamespace(id="test-agent"))

    def __init__(self, svc):
        self._svc = svc

    def _get_approval_service(self):
        return self._svc


def _click(ch, interaction, cid, values=None):
    data = {"custom_id": cid}
    if values is not None:
        data["values"] = values
    interaction._data = data
    return _run(ch.handle_approval_component(interaction))


# ── panel building ────────────────────────────────────────────────────

def test_panel_empty():
    svc = FakeService()
    ch = FakeChannel(svc)
    interaction = FakeInteraction()
    embed, view = _run(ch._build_approval_panel(interaction, mode="all"))
    assert "無待審批" in embed.description, embed.description
    cids = {getattr(it, "custom_id", None) for it in view.children}
    assert any(c.startswith("bd_approval:refresh:") for c in cids if c)
    assert any(c.startswith("bd_approval:toggle:") for c in cids if c)


def test_panel_with_pending():
    svc = FakeService([
        _pending("r1", tool="bash"),
        _pending("r2", tool="file.write", severity="high"),
    ])
    ch = FakeChannel(svc)
    interaction = FakeInteraction()
    embed, view = _run(ch._build_approval_panel(interaction, mode="all"))
    assert "bash" in embed.description and "file.write" in embed.description
    selects = [it for it in view.children if hasattr(it, "options")]
    assert len(selects) == 1 and selects[0].custom_id == SELECT_ID
    assert [o.value for o in selects[0].options] == ["r1", "r2"]
    cids = {getattr(it, "custom_id", None) for it in view.children}
    assert any(c.startswith("bd_approval:refresh:") for c in cids if c)
    assert any(c.startswith("bd_approval:toggle:") for c in cids if c)


def test_panel_current_mode_root_session():
    svc = FakeService([
        _pending("r1", root="discord:ch:100"),
        _pending("r2", root="other-root"),
    ])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(channel_id=100)
    embed, _ = _run(ch._build_approval_panel(interaction, mode="current"))
    assert "r1" in embed.description and "r2" not in embed.description


# ── request card ──────────────────────────────────────────────────────

def test_request_card_buttons():
    svc = FakeService([_pending("r1", tool="bash")])
    ch = FakeChannel(svc)
    embed, view = _run(ch._build_request_card(svc.pending["r1"]))
    assert embed.title == "🛡️ Approval Required"
    cids = [getattr(it, "custom_id", None) for it in view.children]
    assert f"{APPROVE_ID}r1" in cids
    assert f"{DENY_ID}r1" in cids
    assert f"{CANCEL_ID}r1" in cids
    assert f"{APPROVE_PATTERN_ID}r1" not in cids  # not generalized


def test_request_card_generalized_shows_pattern():
    svc = FakeService([_pending("r1", generalized=True)])
    ch = FakeChannel(svc)
    embed, view = _run(ch._build_request_card(svc.pending["r1"]))
    cids = [getattr(it, "custom_id", None) for it in view.children]
    assert f"{APPROVE_PATTERN_ID}r1" in cids, cids


def test_request_card_back_button():
    svc = FakeService([_pending("r1")])
    ch = FakeChannel(svc)
    embed, view = _run(
        ch._build_request_card(svc.pending["r1"], back_mode="all"),
    )
    cids = [getattr(it, "custom_id", None) for it in view.children]
    assert "bd_approval:back:all" in cids, cids


# ── action routing ────────────────────────────────────────────────────

def test_approve_action_resolves_exact():
    svc = FakeService([_pending("r1", user_id=1)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, f"{APPROVE_ID}r1")
    assert svc.resolved == [("r1", "approved", "exact")], svc.resolved
    assert interaction.response.edited is not None


def test_approve_pattern_action_resolves_similar():
    svc = FakeService([_pending("r1", user_id=1)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, f"{APPROVE_PATTERN_ID}r1")
    assert svc.resolved == [("r1", "approved", "similar")], svc.resolved


def test_deny_action_resolves_denied():
    svc = FakeService([_pending("r1", user_id=1)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, f"{DENY_ID}r1")
    assert svc.resolved == [("r1", "denied", None)], svc.resolved


def test_cancel_action_resolves_denied():
    svc = FakeService([_pending("r1", user_id=1)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, f"{CANCEL_ID}r1")
    assert svc.resolved == [("r1", "denied", None)], svc.resolved


def test_action_missing_request():
    svc = FakeService([])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, f"{APPROVE_ID}nope")
    assert svc.resolved == []
    assert "不存在" in interaction.response.sent["content"]


def test_action_denied_for_other_user():
    svc = FakeService([_pending("r1", user_id=1)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=2)  # not requester, not admin
    _click(ch, interaction, f"{APPROVE_ID}r1")
    assert svc.resolved == []
    assert "無權限" in interaction.response.sent["content"]


def test_action_allowed_for_requester():
    svc = FakeService([_pending("r1", user_id=42)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=42)
    _click(ch, interaction, f"{DENY_ID}r1")
    assert svc.resolved == [("r1", "denied", None)]


def test_action_allowed_for_guild_shared():
    # Request owned by the shared guild chat context (guild:<channel_id>).
    pending = _pending("r1", user_id=1)
    pending.user_id = "guild:100"
    svc = FakeService([pending])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=2, channel_id=100)
    _click(ch, interaction, f"{APPROVE_ID}r1")
    assert svc.resolved == [("r1", "approved", "exact")]


def test_action_allowed_for_admin():
    svc = FakeService([_pending("r1", user_id=1)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=2)
    interaction.user.guild_permissions.administrator = True
    _click(ch, interaction, f"{APPROVE_ID}r1")
    assert svc.resolved == [("r1", "approved", "exact")]


def test_action_denied_for_other_agent():
    svc = FakeService([_pending("r1", user_id=1, agent_id="other-agent")])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, f"{APPROVE_ID}r1")
    assert svc.resolved == []
    assert "其他 Agent" in interaction.response.sent["content"]


def test_select_opens_request_card():
    svc = FakeService([_pending("r1", tool="bash")])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, SELECT_ID, values=["r1"])
    edited = interaction.response.edited
    assert edited is not None
    assert edited["embed"].title == "🛡️ Approval Required"
    cids = [getattr(it, "custom_id", None) for it in edited["view"].children]
    assert f"{APPROVE_ID}r1" in cids


def test_refresh_and_toggle_routing():
    svc = FakeService([_pending("r1", user_id=1)])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    _click(ch, interaction, "bd_approval:refresh:all")
    assert interaction.response.edited is not None
    _click(ch, interaction, "bd_approval:toggle:current")
    assert interaction.response.edited is not None
    _click(ch, interaction, "bd_approval:back:all")
    assert interaction.response.edited is not None


def test_unrelated_component_not_claimed():
    svc = FakeService([_pending("r1")])
    ch = FakeChannel(svc)
    interaction = FakeInteraction(user_id=1)
    interaction._data = {"custom_id": "bd_model:select"}
    claimed = _run(ch.handle_approval_component(interaction))
    assert claimed is False


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"PASS {t.__name__}")
    print(f"ALL PASS: {len(tests)} approval panel tests")


if __name__ == "__main__":
    main()
