# -*- coding: utf-8 -*-
"""Offline test for v1.3.0 shared-session + sender-prefix logic."""
import sys
import types
from types import SimpleNamespace

# The plugin dir contains a hyphen, so build a synthetic package namespace
# to make the relative imports inside channel.py resolvable.
_PLUGIN_DIR = r"C:\Users\88090\.copaw\plugins\better-discord"
_pkg = types.ModuleType("better_discord")
_pkg.__path__ = [_PLUGIN_DIR]
sys.modules["better_discord"] = _pkg

from better_discord.channel import BetterDiscordChannel, __version__

print("version:", __version__)
assert __version__ == "1.3.0", "version mismatch"


def fake_member(display_name, name):
    return SimpleNamespace(display_name=display_name, name=name)


def fake_user(global_name, name):
    return SimpleNamespace(global_name=global_name, name=name)


class FakeClient:
    def __init__(self):
        self.channels = {
            111: SimpleNamespace(
                guild=SimpleNamespace(
                    get_member=lambda uid: (
                        fake_member("阿喜（暱稱）", "ahsi") if uid == 123 else None
                    ),
                ),
            ),
        }
        self.users = {456: fake_user("阿茹", "aru")}

    def get_channel(self, cid):
        return self.channels.get(cid)

    def get_user(self, uid):
        return self.users.get(uid)


# Build a channel instance without a real discord client (enabled=False)
ch = BetterDiscordChannel(
    process=SimpleNamespace(),
    enabled=False,
    token="",
    http_proxy="",
    http_proxy_auth="",
    bot_prefix="",
)
ch._client = FakeClient()

from qwenpaw.schemas import AgentRequest  # noqa: E402


def mk_native(user_id, sender_id, channel_id, text, is_dm=False):
    return {
        "channel_id": "better_discord",
        "sender_id": sender_id,
        "acl_sender_id": str(user_id),
        "content_parts": [
            {"type": "text", "text": text},
        ],
        "meta": {
            "user_id": str(user_id),
            "channel_id": str(channel_id),
            "guild_id": "999",
            "message_id": "777",
            "is_dm": is_dm,
            "is_group": not is_dm,
        },
    }


# Case 1: guild channel, member with nickname -> shared user_id + prefixed text
req = ch.build_agent_request_from_native(
    mk_native(123, "ahsi", 111, "你好")
)
assert isinstance(req, AgentRequest), type(req)
assert req.user_id == "guild:111", req.user_id
text = req.input[0].content[0].text
print("C1 text:", repr(text))
assert text == "阿喜（暱稱）(123): 你好", text

# Case 2: guild channel, user without nickname -> global_name
req = ch.build_agent_request_from_native(
    mk_native(456, "aru", 111, "早安")
)
text = req.input[0].content[0].text
print("C2 text:", repr(text))
assert text == "阿茹(456): 早安", text
assert req.user_id == "guild:111", req.user_id

# Case 3: DM -> untouched user_id, no prefix
req = ch.build_agent_request_from_native(
    mk_native(123, "ahsi", 111, "私訊你好", is_dm=True)
)
print("C3 user_id:", req.user_id, "text:", repr(req.input[0].content[0].text))
assert req.user_id == "123", req.user_id
assert req.input[0].content[0].text == "私訊你好"

# Case 4: guild channel, unknown user (cache miss) -> fallback to
# native sender_id username ("ghost"), not the raw numeric id
req = ch.build_agent_request_from_native(
    mk_native(999, "ghost", 111, "測試")
)
text = req.input[0].content[0].text
print("C4 text:", repr(text))
assert text == "ghost(999): 測試", text

# Case 4b: cache miss AND sender_id has no usable name (pure digits) ->
# degrade to raw user id
req = ch.build_agent_request_from_native(
    mk_native(999, "888", 111, "測試")
)
text = req.input[0].content[0].text
print("C4b text:", repr(text))
assert text == "999(999): 測試", text

# Case 4c: legacy discriminator format -> username only
req = ch.build_agent_request_from_native(
    mk_native(999, "ghost#1234", 111, "測試")
)
text = req.input[0].content[0].text
print("C4c text:", repr(text))
assert text == "ghost(999): 測試", text

# Case 5: multiple text parts in one message
native = mk_native(123, "ahsi", 111, "第一部分")
native["content_parts"].append({"type": "text", "text": "第二部分"})
req = ch.build_agent_request_from_native(native)
texts = [p.text for p in req.input[0].content]
print("C5 texts:", texts)
assert texts == ["阿喜（暱稱）(123): 第一部分", "阿喜（暱稱）(123): 第二部分"], texts

# Case 6: slash command -> NO prefix (CommandHandler needs exact "/cmd"),
# but user_id is still normalized to the shared guild session.
native = mk_native(123, "ahsi", 111, "/new")
native["meta"]["is_slash"] = True
req = ch.build_agent_request_from_native(native)
text = req.input[0].content[0].text
print("C6 text:", repr(text), "user_id:", req.user_id)
assert text == "/new", text
assert req.user_id == "guild:111", req.user_id

print("ALL TESTS PASSED")
