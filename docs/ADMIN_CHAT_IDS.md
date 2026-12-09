# Configuring ADMIN_CHAT_IDS

`ADMIN_CHAT_IDS` restricts `/scan`, `/scanforex` and `/testforex` to the
administrator. `/start`, `/status` and `/performance` stay public, and everyone
who subscribed keeps receiving signals.

## 1. Find your Telegram id

Either:

* Send any message to a bot such as `@userinfobot` in Telegram. It replies with
  your numeric id (a positive number such as `123456789`).
* Or open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` in your own
  browser after sending your bot a message, and read `message.from.id`. Do not
  paste that URL, which contains your token, anywhere else.

A group chat id is negative (for example `-1001234567890`). The bot matches both
the chat id and the sender's user id.

## 2. Set the variable in Railway

Service, Variables, New Variable:

```
ADMIN_CHAT_IDS=123456789
```

Several ids: separate with commas, `123456789,987654321`. Spaces are ignored and
invalid entries are skipped. Redeploy so the service restarts.

## 3. Verify

* Startup log: `Administrator commands restricted to 1 id(s).`
* `/status` shows `Scan commands: administrator only`.
* From your account `/scan` works. From any other account it answers
  `This command is restricted to the administrator.` and nothing is scanned.

## Notes

* If the variable is unset or contains no valid id, the commands are open to all
  subscribers and the startup log says
  `ADMIN_CHAT_IDS is not set: /scan, /scanforex and /testforex are open`.
* A mistyped id locks you out of the three commands, not out of the bot.
  Correct the variable and redeploy.
* Manual scans are also limited to one per market per 60 seconds
  (`MANUAL_SCAN_COOLDOWN_SECONDS`) to protect API quota.
