# -*- coding: utf-8 -*-
"""Unit tests for the interactive model panel (model_panel.py).

Mocks ProviderManager to verify option building, provider filtering,
active markers, emoji capabilities, and the >25-model grouping logic.
No network or Discord gateway involved.
"""
import asyncio
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PLUGIN_DIR = Path(__file__).resolve().parents[1]

_pkg = types.ModuleType("better_discord")
_pkg.__path__ = [str(PLUGIN_DIR)]
sys.modules["better_discord"] = _pkg

from better_discord.model_panel import (  # noqa: E402
    DISCORD_SELECT_MAX,
    INFO_ID,
    ModelPanelMixin,
    RESET_ID,
    SELECT_ID,
    SELECT_PROVIDER_ID,
)


class FakeChannel(ModelPanelMixin):
    _workspace = SimpleNamespace(
        config=SimpleNamespace(
            active_model=SimpleNamespace(
                provider_id="openai",
                model="gpt-4o",
            ),
            id="test-agent",
        ),
    )


def _model(mid, *, image=False, video=False, multimodal=None):
    return SimpleNamespace(
        id=mid,
        name=mid,
        supports_image=image,
        supports_video=video,
        supports_multimodal=multimodal,
        probe_source=None,
    )


def _provider(pid, name, models, *, require_key=True, has_key=True, extra=()):
    return SimpleNamespace(
        id=pid,
        name=name,
        models=models,
        extra_models=list(extra),
        require_api_key=require_key,
        api_key="sk-test" if has_key else "",
    )


def _run(coro):
    return asyncio.run(coro)


async def _async_val(val):
    return val


def test_filter_configured_providers():
    """Only usable providers survive (key present when required, models exist)."""
    ch = FakeChannel()
    infos = [
        _provider("with-key", "WithKey", [_model("m1")], has_key=True),
        _provider("no-key", "NoKey", [_model("m2")], has_key=False),
        _provider("no-key-needed", "Local", [_model("m3")], require_key=False, has_key=False),
        _provider("no-models", "Empty", [], has_key=True),
    ]
    manager = SimpleNamespace(
        list_provider_info=lambda: _async_val(infos),
    )
    out = _run(ch._list_configured_providers(manager))
    ids = [p.id for p in out]
    assert ids == ["with-key", "no-key-needed"], "FAIL filter: %s" % ids


def test_simple_view_single_select():
    """<=25 models -> one select; active marker and emoji present."""
    ch = FakeChannel()
    infos = [
        _provider(
            "openai",
            "OpenAI",
            [_model("gpt-4o", image=True), _model("gpt-4o-mini")],
            has_key=True,
        ),
        _provider(
            "deepseek",
            "DeepSeek",
            [_model("deepseek-v4-flash", video=True)],
            has_key=True,
        ),
    ]
    view = _run(ch._build_view(infos, ch._workspace.config.active_model))
    selects = [it for it in view.children if hasattr(it, "options")]
    assert len(selects) == 1, "FAIL: expected single select"
    assert selects[0].custom_id == SELECT_ID
    opts = selects[0].options
    values = [o.value for o in opts]
    assert values == [
        "openai:gpt-4o",
        "openai:gpt-4o-mini",
        "deepseek:deepseek-v4-flash",
    ], "FAIL values: %s" % values
    # Active model marked.
    assert opts[0].description.startswith("✅"), "FAIL active marker"
    # Capability emoji (discord.py wraps str emoji into PartialEmoji).
    # Must be single codepoint without U+FE0F or Discord rejects the option.
    assert str(opts[0].emoji) == "📷", "FAIL image emoji"
    assert str(opts[2].emoji) == "🎥", "FAIL video emoji"
    for opt in opts:
        if opt.emoji is not None:
            assert "\ufe0f" not in str(opt.emoji), (
                "FAIL emoji with FE0F: %s" % str(opt.emoji)
            )
    # Buttons present.
    cids = {getattr(it, "custom_id", None) for it in view.children}
    assert RESET_ID in cids and INFO_ID in cids, "FAIL buttons: %s" % cids


def test_grouping_over_25_models():
    """>25 models -> one select per provider, each within the 25 limit."""
    ch = FakeChannel()
    infos = [
        _provider(
            "p-a",
            "ProviderA",
            [_model(f"a-{i}") for i in range(15)],
            has_key=True,
        ),
        _provider(
            "p-b",
            "ProviderB",
            [_model(f"b-{i}") for i in range(15)],
            has_key=True,
        ),
    ]
    active = SimpleNamespace(provider_id="p-a", model="a-0")
    view = _run(ch._build_view(infos, active))
    selects = [it for it in view.children if hasattr(it, "options")]
    assert len(selects) == 2, "FAIL: expected 2 selects, got %d" % len(selects)
    for sel in selects:
        assert len(sel.options) <= DISCORD_SELECT_MAX
        assert sel.custom_id.startswith(SELECT_PROVIDER_ID)
    # All 30 models represented across selects.
    total = sum(len(sel.options) for sel in selects)
    assert total == 30, "FAIL total options: %d" % total


def test_single_provider_26_models_two_chunks():
    """One provider with 26 models -> two selects (25 + 1)."""
    ch = FakeChannel()
    infos = [
        _provider(
            "big",
            "BigProvider",
            [_model(f"m-{i}") for i in range(26)],
            has_key=True,
        ),
    ]
    active = SimpleNamespace(provider_id="big", model="m-0")
    view = _run(ch._build_view(infos, active))
    selects = [it for it in view.children if hasattr(it, "options")]
    assert len(selects) == 2, "FAIL: expected 2 chunked selects"
    assert len(selects[0].options) == 25 and len(selects[1].options) == 1


def main():
    test_filter_configured_providers()
    test_simple_view_single_select()
    test_grouping_over_25_models()
    test_single_provider_26_models_two_chunks()
    print("ALL PASS: model panel view building (filter, emoji, active, grouping)")


if __name__ == "__main__":
    main()
