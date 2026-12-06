# Aviator Signal Bot

Telegram bot (aiogram 3, webhook mode) that hands out random Aviator-style
signals, lets users reveal a simulated round result, and tracks history and
hit rate. Built as a coding test project.

## Deploy on Render (Web Service)

1. Push this repo to GitHub.
2. Render -> New -> Web Service -> connect the repo.
3. Build command: `pip install -r requirements.txt`
4. Start command: `python bot.py`
5. Environment variables (see `.env.example`):
   `BOT_TOKEN`, `ADMIN_ID` (optional), `WEBHOOK_SECRET`, `RENDER_EXTERNAL_URL`
6. Point an UptimeRobot HTTP(s) monitor at the service URL (5-minute interval).

Free instances have an ephemeral filesystem, so the SQLite history resets on
every restart or redeploy.
