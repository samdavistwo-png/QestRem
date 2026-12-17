"""Discord Quest & Orbs reminder bot. Configure with environment variables; see README.md."""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("quest-reminder-bot")
DB_PATH = Path(os.getenv("QUEST_DB_PATH", "quests.db"))
FEED_URL = os.getenv("QUEST_FEED_URL", "").strip()
POLL_MINUTES = max(5, int(os.getenv("FEED_POLL_MINUTES", "15")))
REWARDS = ["Orbs", "Avatar Decoration", "In-Game Item", "Nitro / Other"]
COLORS = {"Orbs": discord.Color.purple(), "Avatar Decoration": discord.Color.teal(), "In-Game Item": discord.Color.gold()}


class Database:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS guild_config(guild_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, role_id INTEGER);
                CREATE TABLE IF NOT EXISTS quests(id INTEGER PRIMARY KEY AUTOINCREMENT, external_id TEXT UNIQUE, title TEXT NOT NULL, reward_type TEXT NOT NULL, reward_detail TEXT NOT NULL, task_summary TEXT NOT NULL, quest_url TEXT, expires_at INTEGER NOT NULL, alert_48h INTEGER NOT NULL DEFAULT 0, alert_24h INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS user_state(user_id INTEGER NOT NULL, quest_id INTEGER NOT NULL, dm_remind INTEGER NOT NULL DEFAULT 0, claimed INTEGER NOT NULL DEFAULT 0, dm_48h INTEGER NOT NULL DEFAULT 0, dm_24h INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user_id, quest_id), FOREIGN KEY(quest_id) REFERENCES quests(id) ON DELETE CASCADE);
            """)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def configs(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM guild_config").fetchall()

    def quests(self, active=False):
        with self.connect() as db:
            sql = "SELECT * FROM quests" + (" WHERE expires_at > ? ORDER BY expires_at" if active else " ORDER BY id")
            return db.execute(sql, (int(datetime.now(timezone.utc).timestamp()),) if active else ()).fetchall()

    def get(self, quest_id):
        with self.connect() as db:
            return db.execute("SELECT * FROM quests WHERE id=?", (quest_id,)).fetchone()

    def add(self, data, external_id=None):
        now = int(datetime.now(timezone.utc).timestamp())
        with self.connect() as db:
            if external_id is not None:
                existing = db.execute("SELECT id FROM quests WHERE external_id=?", (external_id,)).fetchone()
                if existing:
                    db.execute("UPDATE quests SET title=?,reward_type=?,reward_detail=?,task_summary=?,quest_url=?,expires_at=? WHERE id=?", (*data, existing["id"]))
                    return existing["id"], False
            cur = db.execute("INSERT INTO quests(external_id,title,reward_type,reward_detail,task_summary,quest_url,expires_at) VALUES(?,?,?,?,?,?,?)", (external_id, *data))
            return cur.lastrowid, True

    def due(self, window, now):
        hours = 48 if window == "48h" else 24
        with self.connect() as db:
            return db.execute(f"SELECT * FROM quests WHERE alert_{window}=0 AND expires_at>? AND expires_at<=?", (now, now + hours * 3600)).fetchall()

    def mark_alert(self, quest_id, window):
        with self.connect() as db:
            db.execute(f"UPDATE quests SET alert_{window}=1 WHERE id=?", (quest_id,))

    def toggle_dm(self, user_id, quest_id):
        with self.connect() as db:
            row = db.execute("SELECT dm_remind FROM user_state WHERE user_id=? AND quest_id=?", (user_id, quest_id)).fetchone()
            enabled = not (row and row["dm_remind"])
            db.execute("INSERT INTO user_state(user_id,quest_id,dm_remind) VALUES(?,?,?) ON CONFLICT(user_id,quest_id) DO UPDATE SET dm_remind=excluded.dm_remind,claimed=CASE WHEN excluded.dm_remind=1 THEN 0 ELSE claimed END", (user_id, quest_id, int(enabled)))
            return enabled

    def claim(self, user_id, quest_id):
        with self.connect() as db:
            db.execute("INSERT INTO user_state(user_id,quest_id,claimed,dm_remind) VALUES(?,?,1,0) ON CONFLICT(user_id,quest_id) DO UPDATE SET claimed=1,dm_remind=0", (user_id, quest_id))

    def due_dms(self, window, now):
        hours = 48 if window == "48h" else 24
        with self.connect() as db:
            return db.execute(
                f"""SELECT u.user_id,u.quest_id,q.title,q.reward_type,q.reward_detail,
                           q.task_summary,q.quest_url,q.expires_at
                    FROM user_state u JOIN quests q ON q.id=u.quest_id
                    WHERE u.dm_remind=1 AND u.claimed=0 AND u.dm_{window}=0
                      AND q.expires_at>? AND q.expires_at<=?""",
                (now, now + hours * 3600),
            ).fetchall()

    def mark_dm(self, user_id, quest_id, window):
        with self.connect() as db:
            db.execute(
                f"UPDATE user_state SET dm_{window}=1 WHERE user_id=? AND quest_id=?",
                (user_id, quest_id),
            )


def expiry(raw: str) -> int:
    text = raw.strip()
    now = datetime.now(timezone.utc)
    if text.lower().endswith("h"):
        return int((now + timedelta(hours=float(text[:-1]))).timestamp())
    if text.lower().endswith("d"):
        return int((now + timedelta(days=float(text[:-1]))).timestamp())
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())


def embed(q: Any, heading="Active Quest"):
    result = discord.Embed(title=f"{heading}: {q['title']}", description=q["task_summary"], color=COLORS.get(q["reward_type"], discord.Color.blurple()))
    result.add_field(name="Reward", value=f"**{q['reward_type']}** - {q['reward_detail']}", inline=True)
    result.add_field(name="Ends", value=f"<t:{q['expires_at']}:F>\n(<t:{q['expires_at']}:R>)", inline=True)
    if q["quest_url"]:
        result.add_field(name="Quest Link", value=f"[Open Quest]({q['quest_url']})", inline=False)
    return result


class QuestView(discord.ui.View):
    def __init__(self, db, quest_id):
        super().__init__(timeout=None)
        self.db, self.quest_id = db, quest_id
        dm = discord.ui.Button(label="DM Me Before Expiry", style=discord.ButtonStyle.primary, custom_id=f"quest_dm:{quest_id}")
        claim = discord.ui.Button(label="I Claimed It", style=discord.ButtonStyle.success, custom_id=f"quest_claim:{quest_id}")
        dm.callback, claim.callback = self.on_dm, self.on_claim
        self.add_item(dm)
        self.add_item(claim)

    async def on_dm(self, interaction):
        q = self.db.get(self.quest_id)
        if not q:
            return await interaction.response.send_message("This quest is no longer active.", ephemeral=True)
        enabled = self.db.toggle_dm(interaction.user.id, self.quest_id)
        await interaction.response.send_message(f"Personal reminders {'ON' if enabled else 'OFF'} for **{q['title']}**.", ephemeral=True)

    async def on_claim(self, interaction):
        q = self.db.get(self.quest_id)
        if not q:
            return await interaction.response.send_message("This quest is no longer active.", ephemeral=True)
        self.db.claim(interaction.user.id, self.quest_id)
        await interaction.response.send_message(f"Marked **{q['title']}** as claimed.", ephemeral=True)


class QuestBot(commands.Bot):
    def __init__(self, database):
        super().__init__(command_prefix="!", intents=discord.Intents.default())
        self.db, self.session = database, None

    async def setup_hook(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        for q in self.db.quests(active=True):
            self.add_view(QuestView(self.db, q["id"]))
        self.feed_loop.change_interval(minutes=POLL_MINUTES)
        self.feed_loop.start()
        self.alert_loop.start()
        await self.tree.sync()

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()
        await super().close()

    async def broadcast(self, content, q):
        for cfg in self.db.configs():
            channel = self.get_channel(cfg["channel_id"])
            if not isinstance(channel, discord.TextChannel):
                continue
            ping = f"<@&{cfg['role_id']}> " if cfg["role_id"] else ""
            try:
                await channel.send(content=ping + content, embed=embed(q), view=QuestView(self.db, q["id"]))
            except discord.Forbidden:
                log.warning("Missing send/embed permission in channel %s", cfg["channel_id"])

    async def sync_feed(self):
        if not FEED_URL or not self.session:
            return 0
        try:
            async with self.session.get(FEED_URL) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)
        except (aiohttp.ClientError, ValueError) as exc:
            log.warning("Could not read quest feed: %s", exc)
            return 0
        items = payload.get("quests", []) if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            log.warning("Quest feed must be a JSON array or an object with a quests array")
            return 0
        count, now = 0, int(datetime.now(timezone.utc).timestamp())
        for item in items:
            try:
                expires_at = expiry(str(item["expires_at"]))
                if expires_at <= now:
                    continue
                data = (str(item["title"]), str(item.get("reward_type", "Orbs")), str(item.get("reward_detail", "Discord Quest Reward")), str(item.get("task_summary", "Complete the quest before it expires.")), item.get("quest_url"), expires_at)
                quest_id, is_new = self.db.add(data, str(item["id"]))
            except (KeyError, TypeError, ValueError) as exc:
                log.warning("Skipping malformed quest %r: %s", item, exc)
                continue
            if is_new:
                q = self.db.get(quest_id)
                await self.broadcast(f"New quest! Ends <t:{q['expires_at']}:R>.", q)
                count += 1
        return count

    @tasks.loop(minutes=15)
    async def feed_loop(self):
        count = await self.sync_feed()
        if count:
            log.info("Announced %d new quest(s)", count)

    @feed_loop.before_loop
    async def before_feed(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=10)
    async def alert_loop(self):
        now = int(datetime.now(timezone.utc).timestamp())
        for window, label in (("48h", "2 days"), ("24h", "1 day")):
            for q in self.db.due(window, now):
                await self.broadcast(f"Expiring soon! **{q['title']}** ends in under **{label}** (<t:{q['expires_at']}:R>).", q)
                self.db.mark_alert(q["id"], window)
            for row in self.db.due_dms(window, now):
                user = self.get_user(row["user_id"])
                if user is None:
                    try:
                        user = await self.fetch_user(row["user_id"])
                    except discord.HTTPException:
                        log.warning("Could not fetch user %s for quest reminder", row["user_id"])
                        continue
                try:
                    await user.send(
                        f"Reminder: **{row['title']}** expires in under **{label}** "
                        f"(<t:{row['expires_at']}:R>).",
                        embed=embed(row, f"Expiring in under {label}"),
                    )
                except discord.Forbidden:
                    log.info("Could not DM user %s; reminders disabled for this quest", row["user_id"])
                    self.db.mark_dm(row["user_id"], row["quest_id"], window)
                except discord.HTTPException as exc:
                    log.warning("Failed to send quest reminder to user %s: %s", row["user_id"], exc)
                else:
                    self.db.mark_dm(row["user_id"], row["quest_id"], window)

    @alert_loop.before_loop
    async def before_alerts(self):
        await self.wait_until_ready()


db = Database(DB_PATH)
bot = QuestBot(db)


@bot.tree.command(name="setup_quests", description="Configure automatic quest alerts.")
@app_commands.checks.has_permissions(manage_guild=True)
async def setup_quests(interaction: discord.Interaction, channel: discord.TextChannel, ping_role: discord.Role | None = None):
    if not interaction.guild:
        return await interaction.response.send_message("Run this command inside a server.", ephemeral=True)
    with db.connect() as conn:
        conn.execute("INSERT INTO guild_config VALUES(?,?,?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,role_id=excluded.role_id", (interaction.guild.id, channel.id, ping_role.id if ping_role else None))
    await interaction.response.send_message(f"Quest alerts enabled in {channel.mention}.", ephemeral=True)


@bot.tree.command(name="quest_sync", description="Fetch the quest feed now.")
@app_commands.checks.has_permissions(manage_guild=True)
async def quest_sync(interaction: discord.Interaction):
    if not FEED_URL:
        return await interaction.response.send_message("QUEST_FEED_URL is not configured.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    count = await bot.sync_feed()
    await interaction.followup.send(f"Sync complete; announced {count} new quest(s).", ephemeral=True)


@bot.tree.command(name="quest_list", description="List active quests.")
async def quest_list(interaction: discord.Interaction):
    active = db.quests(active=True)
    if not active:
        return await interaction.response.send_message("No active quests right now.", ephemeral=True)
    await interaction.response.send_message(f"{len(active)} active quest(s):", ephemeral=True)
    for q in active[:5]:
        await interaction.followup.send(embed=embed(q), view=QuestView(db, q["id"]), ephemeral=True)


@bot.tree.command(name="quest_add", description="Manually add a quest.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(reward_type=[app_commands.Choice(name=value, value=value) for value in REWARDS])
async def quest_add(interaction: discord.Interaction, title: str, reward_type: app_commands.Choice[str], reward_detail: str, task_summary: str, expires: str, quest_url: str | None = None):
    try:
        expires_at = expiry(expires)
        if expires_at <= int(datetime.now(timezone.utc).timestamp()):
            raise ValueError("expiry is in the past")
    except ValueError:
        return await interaction.response.send_message("Use a future expiry such as `48h`, `5d`, or a UTC ISO timestamp.", ephemeral=True)
    quest_id, _ = db.add((title, reward_type.value, reward_detail, task_summary, quest_url, expires_at))
    q = db.get(quest_id)
    await interaction.response.send_message(f"Added **{title}**.", ephemeral=True)
    await bot.broadcast(f"New quest! Ends <t:{expires_at}:R>.", q)


@setup_quests.error
@quest_sync.error
@quest_add.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("You need the Manage Server permission.", ephemeral=True)
    else:
        log.exception("Slash command failed", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message("Something went wrong.", ephemeral=True)


def main():
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Set DISCORD_TOKEN in the environment or .env file.")
    bot.run(token)


if __name__ == "__main__":
    main()
