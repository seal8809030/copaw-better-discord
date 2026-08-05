# Better Discord Channel for QwenPaw

An enhanced Discord channel plugin for [QwenPaw](https://github.com/agentscope-ai/QwenPaw) 2.0+, turning the built-in Discord integration into a richer bot experience.

## Features

- **Embed cards** — tool calls (⚡), tool outputs (✅), and thinking (💭) rendered as color-coded Discord embeds
- **Lazy thinking threads** — tool activity is streamed into a dedicated thread under the triggering message
- **Cron thinking threads** — for scheduled (cron) runs there is no triggering message, so the channel auto-posts an anchor message `任務名稱 : <job_name>` and creates the thinking thread under it; tool calls, outputs, and reasoning from the cron run are kept inside that thread while the final reply still goes to the main channel
- **LLM-based thread renaming** — the thinking thread is renamed automatically with a concise title (supports Traditional/Simplified Chinese detection), plus a live context-token usage suffix (`| 12.9K/128K - 9.8%`)
- **Typing indicators** — the bot shows "typing…" while a request is being processed
- **Table → image rendering** — Markdown tables in replies are rendered as clean dark-theme PNG images; each removed table is replaced by a circled-digit marker (①, ②, …) and each image is sent with the matching marker as its caption
- **Native replies** — final answers reply directly to the triggering message
- **Dynamic slash commands** — QwenPaw's daemon / control / conversation commands are registered as Discord slash commands automatically

## Requirements

- QwenPaw 2.0+ (plugin system)
- Python 3.11+
- `discord.py` and `playwright` (Chromium) for table rendering

## Installation

1. Copy this directory into QwenPaw's `plugins/` folder (or install via the plugin manager).
2. Enable the `better_discord` channel in your QwenPaw config and set your bot token:

   ```json
   {
     "channels": {
       "better_discord": {
         "enabled": true,
         "bot_token": "YOUR_BOT_TOKEN",
         "bot_prefix": ""
       }
     }
   }
   ```

3. Install Playwright Chromium for table rendering:

   ```bash
   playwright install chromium
   ```

4. Restart QwenPaw.

## Configuration

| Field | Type | Default | Description |
|---|---|---|---|
| `bot_token` | string | — | Discord bot token (required) |
| `bot_prefix` | string | `""` | Optional prefix for bot messages |
| `http_proxy` | string | `""` | Optional HTTP proxy for Discord connections |
| `http_proxy_auth` | string | `""` | `user:password` for the proxy, if required |

Additional behavior can be tuned via the channel constructor kwargs (`show_tool_details`, `filter_tool_messages`, `filter_thinking`, `thread_auto_archive`, `typing_interval`, `rename_model`, …).

## Development

```
channel.py      channel class + lifecycle/streaming wiring
content.py      pure text/format helpers
embeds.py       Discord embed builders
indicators.py   typing indicator mixin
sender.py       send pipeline (tables → images, native replies)
slash.py        dynamic slash-command registration
threads.py      thinking threads + LLM naming
table_renderer.py  Markdown table → PNG rendering
```

Run offline structural checks with:

```bash
python -m py_compile *.py
```

## License

[MIT](LICENSE)
