# Isolated Railway TEST service

For a second, separate service (for example `illustrious-analysis`) that runs
this branch with its own Telegram bot and its own database. Nothing here touches
the production service. PAPER TRADING ONLY.

## What the repository provides
- `requirements.txt`: dependencies (Python 3.10+; tested on 3.13).
- `Procfile`: `worker: python main.py`. Used only when the service settings have
  no start command. The bot is a long-running polling worker: no port, no domain.
- `DATABASE_PATH`: read from the environment. Startup warns if it is not absolute.
- All secrets are read from environment variables only. None are in the code.

## Variables for the test service (names only)
| Name | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | the TEST bot's own token, typed in Railway only |
| `DATABASE_PATH` | `/app/data/signals.db` |
| `ADMIN_CHAT_IDS` | your numeric Telegram user id (needed for `/export`) |
| `SHADOW_ENABLED` | `true` (explicit; the code default is off). TEST service only: never set it on production |
| `TWELVE_DATA_API_KEY` | leave unset (Forex is skipped) or use a separate test key |

Production keeps `SHADOW_ENABLED` unset (off). Do not copy variables from production, do not use Shared Variables or
`${{...}}` references to another service, and do not set strategy variables.

## Isolation checklist
1. Own volume `illustrious-analysis-volume`, mounted at `/app/data`, attached to
   this service only.
2. A bot token different from production (the same token on two services makes
   Telegram reject one of them).
3. Source: this repository, branch `feature/marketscope-selective-foundation`.
4. Start from an empty database. Never restore a production copy.

## After the first deploy (read-only checks)
- Logs show `Database path: /app/data/signals.db` and
  `MarketScope starting (PAPER TRADING ONLY)`.
- `/start` works in the test bot; `/export` works for the admin in a private chat.
- The production service shows no new deployment.
