# Discord Quest & Orbs Auto-Reminder Bot

A ToS-compliant Python bot using `discord.py` 2.x and SQLite. It polls a JSON quest feed, announces new quests, and posts automatic 48-hour and 24-hour expiry reminders. Members can opt in to personal DM reminders or mark a quest claimed.

## How it works

- Polls `QUEST_FEED_URL` every `FEED_POLL_MINUTES` (minimum 5 minutes).
- Saves feed quests in SQLite and announces newly discovered IDs to configured servers.
- Checks every 10 minutes for 48-hour and 24-hour expiry reminders.
- Does not access Discord's private Quest endpoints; use a public JSON feed you are authorized to use.

Feed format may be either a JSON array or an object containing a `quests` array:

```json
[
  {
    "id": "quest-123",
    "title": "Example Quest",
    "reward_type": "Orbs",
    "reward_detail": "100 Orbs",
    "task_summary": "Complete the listed task in Discord.",
    "expires_at": "2026-12-25T23:59:00Z",
    "quest_url": "https://example.com/quest"
  }
]
```

Each quest requires `id`, `title`, and `expires_at`. Expiry also accepts durations such as `48h` or `5d`.

## Setup

1. Install Python 3.10+ and dependencies:
   ```bash
   python -m pip install -U discord.py python-dotenv aiohttp
   ```
2. Create a Discord application/bot, enable it for your server with the necessary channel send/embed permissions, and set its token as an environment secret.
3. Set environment variables (in a `.env` file or your host's secret manager):
   ```env
   DISCORD_TOKEN=your_bot_token
   QUEST_FEED_URL=https://raw.githubusercontent.com/your-user/your-repo/main/quests_feed.json
   FEED_POLL_MINUTES=15
   QUEST_DB_PATH=quests.db
   ```
4. Start the bot:
   ```bash
   python quest_reminder_bot.py
   ```
5. In each server, run `/setup_quests` to select the alert channel and optional ping role. Use `/quest_sync` to fetch immediately, `/quest_list` to view active quests, or `/quest_add` for a manual fallback.

Keep `.env` and `quests.db` private; never commit your bot token.
