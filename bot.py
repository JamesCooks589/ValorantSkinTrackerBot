"""
Valorant skin tracker Discord bot.

- Watches one channel for store screenshots, reads the 4 skins and saves them
- Wishlists: /want, /unwant, /wishlist  (announces how long you waited when a wanted skin shows up)
- Lookups:   /store, /history, /stats
- Fixes:     /log (enter a store by hand), /refreshskins (re-download the skin list)

Run:  python bot.py   (config comes from .env, see README.md)
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from dotenv import load_dotenv
from rapidfuzz import fuzz, process

import store_reader
from db import Database

load_dotenv()
TOKEN = os.environ["DISCORD_TOKEN"]
STORE_CHANNEL_ID = int(os.environ["STORE_CHANNEL_ID"])
GUILD_ID = int(os.environ["GUILD_ID"]) if os.getenv("GUILD_ID") else None
# Hour (UTC) when the daily store rolls over. Check the "resets in" timer in-game and adjust.
STORE_RESET_UTC_HOUR = int(os.getenv("STORE_RESET_UTC_HOUR", "0"))
AUTO_REFRESH_COOLDOWN = 60 * 60   # don't re-download the skin list more than once an hour

log = logging.getLogger("skinbot")


def store_date_for(dt):
    """Which store 'day' a moment belongs to, given the daily reset hour."""
    return (dt.astimezone(timezone.utc) - timedelta(hours=STORE_RESET_UTC_HOUR)).date()


def today_store_date():
    return store_date_for(datetime.now(timezone.utc))


class SkinBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True     # needed to see attachments on normal messages
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.db = Database()
        self.skins = store_reader.load_skins()          # {"UPPER NAME": "Display Name"}
        self.reader = None
        self.ocr_lock = asyncio.Lock()                  # EasyOCR isn't safe to run in parallel
        self.last_refresh = 0.0

    async def setup_hook(self):
        log.info("Loading EasyOCR model...")
        self.reader = await asyncio.to_thread(store_reader.make_reader)
        if GUILD_ID:   # guild sync is instant; global sync can take up to an hour
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        log.info("Commands synced")

    async def on_ready(self):
        log.info("Logged in as %s, watching channel %s", self.user, STORE_CHANNEL_ID)

    # ---------- skin list ----------

    async def refresh_skins(self):
        new = await asyncio.to_thread(store_reader.load_skins, True)
        added = len(new) - len(self.skins)
        self.skins = new
        self.last_refresh = time.time()
        return added

    def resolve_skin(self, text):
        """Turn user input into a real skin display name (or None)."""
        match = process.extractOne(text.upper(), list(self.skins.keys()), scorer=fuzz.WRatio)
        return self.skins[match[0]] if match and match[1] >= 85 else None

    # ---------- screenshots ----------

    async def on_message(self, message):
        if message.author.bot or message.channel.id != STORE_CHANNEL_ID:
            return
        image = next((a for a in message.attachments
                      if (a.content_type or "").startswith("image/")), None)
        if image is None:
            return

        await message.add_reaction("👀")
        try:
            data = await image.read()
            async with self.ocr_lock:
                boxes = await asyncio.to_thread(store_reader.ocr_boxes, data, self.reader)
            rows, pairs, unmatched = store_reader.match_store(boxes, self.skins)

            # Possibly a brand-new skin: refresh the list once and try matching again (no re-OCR needed)
            if len(rows) != 1 and unmatched and time.time() - self.last_refresh > AUTO_REFRESH_COOLDOWN:
                log.info("Unmatched %s - refreshing skin list", unmatched)
                await self.refresh_skins()
                rows, pairs, unmatched = store_reader.match_store(boxes, self.skins)
        except Exception:
            log.exception("Failed to process screenshot")
            await message.remove_reaction("👀", self.user)
            await message.add_reaction("⚠️")
            await message.reply("Something went wrong reading that screenshot. You can use `/log` instead.",
                                mention_author=False)
            return

        await message.remove_reaction("👀", self.user)

        if len(rows) != 1:
            found = ", ".join(p["skin"] for p in pairs) or "nothing"
            await message.add_reaction("❓")
            await message.reply(
                f"I couldn't find exactly 4 store skins (found: {found}). "
                f"Use `/log` to enter today's store by hand.", mention_author=False)
            return

        skins = [(p["skin"], p["price"]) for p in rows[0]]
        await self.record_store(message.author, store_date_for(message.created_at), skins,
                                channel=message.channel, message=message)

    async def record_store(self, user, store_date, skins, channel, message=None):
        """Save a store and announce any wishlist hits. Shared by screenshots and /log."""
        self.db.save_store(user.id, store_date, skins, message.id if message else None)
        if message:
            await message.add_reaction("✅")
        hits = self.db.check_wishlist_hits(user.id, store_date, [s for s, _ in skins])
        for skin, days in hits:
            waited = "the same day you added it!" if days == 0 else f"after **{days} day{'s' if days != 1 else ''}**"
            await channel.send(f"🎉 {user.mention} **{skin}** finally showed up in your store {waited}")


bot = SkinBot()


# ---------- autocomplete ----------

async def skin_autocomplete(interaction: discord.Interaction, current: str):
    names = list(bot.skins.values())
    if not current:
        picks = sorted(names)[:25]
    else:
        picks = [m[0] for m in process.extract(current, names, scorer=fuzz.WRatio, limit=25)]
    return [app_commands.Choice(name=n, value=n) for n in picks]


# ---------- wishlist commands ----------

@bot.tree.command(description="Add a skin to your wishlist")
@app_commands.autocomplete(skin=skin_autocomplete)
async def want(interaction: discord.Interaction, skin: str):
    name = bot.resolve_skin(skin)
    if not name:
        return await interaction.response.send_message(f"I don't know a skin called **{skin}**.", ephemeral=True)
    if bot.db.add_want(interaction.user.id, name, today_store_date()):
        await interaction.response.send_message(f"🎯 Added **{name}** to your wishlist. The clock is ticking.")
    else:
        await interaction.response.send_message(f"You're already waiting on **{name}**.", ephemeral=True)


@bot.tree.command(description="Remove a skin from your wishlist")
@app_commands.autocomplete(skin=skin_autocomplete)
async def unwant(interaction: discord.Interaction, skin: str):
    name = bot.resolve_skin(skin) or skin
    if bot.db.remove_want(interaction.user.id, name):
        await interaction.response.send_message(f"Removed **{name}** from your wishlist.", ephemeral=True)
    else:
        await interaction.response.send_message(f"**{name}** isn't on your wishlist.", ephemeral=True)


@bot.tree.command(description="Show a wishlist (yours by default)")
async def wishlist(interaction: discord.Interaction, user: discord.User | None = None):
    user = user or interaction.user
    items = bot.db.wishlist(user.id)
    if not items:
        return await interaction.response.send_message(f"{user.display_name}'s wishlist is empty.")
    today = today_store_date()
    lines = []
    for skin, added, found in items:
        if found:
            lines.append(f"✅ ~~{skin}~~ found after {(found - added).days} days")
        else:
            lines.append(f"⏳ **{skin}** waiting {(today - added).days} days")
    embed = discord.Embed(title=f"{user.display_name}'s wishlist", description="\n".join(lines),
                          colour=discord.Colour.red())
    await interaction.response.send_message(embed=embed)


# ---------- lookup commands ----------

@bot.tree.command(description="Show the most recent store logged for someone")
async def store(interaction: discord.Interaction, user: discord.User | None = None):
    user = user or interaction.user
    store_date, skins = bot.db.latest_store(user.id)
    if not skins:
        return await interaction.response.send_message(f"No stores logged for {user.display_name} yet.")
    lines = [f"**{s}**" + (f" · {p:,} VP" if p else "") for s, p in skins]
    embed = discord.Embed(title=f"{user.display_name}'s store · {store_date:%d %b %Y}",
                          description="\n".join(lines), colour=discord.Colour.red())
    await interaction.response.send_message(embed=embed)


@bot.tree.command(description="When has a skin shown up for anyone?")
@app_commands.autocomplete(skin=skin_autocomplete)
async def history(interaction: discord.Interaction, skin: str):
    name = bot.resolve_skin(skin)
    if not name:
        return await interaction.response.send_message(f"I don't know a skin called **{skin}**.", ephemeral=True)
    seen = bot.db.skin_history(name)
    if not seen:
        return await interaction.response.send_message(f"**{name}** hasn't shown up in anyone's store yet.")
    lines = [f"<@{uid}> · {d:%d %b %Y}" for uid, d in seen[:15]]
    if len(seen) > 15:
        lines.append(f"…and {len(seen) - 15} more")
    embed = discord.Embed(title=f"{name}: seen {len(seen)} time{'s' if len(seen) != 1 else ''}",
                          description="\n".join(lines), colour=discord.Colour.red())
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(description="Group stats")
async def stats(interaction: discord.Interaction):
    total, top_skins, per_user = bot.db.stats()
    if not total:
        return await interaction.response.send_message("No stores logged yet.")
    embed = discord.Embed(title="Skin tracker stats", colour=discord.Colour.red(),
                          description=f"{total} stores logged")
    embed.add_field(name="Most common skins",
                    value="\n".join(f"{s} · {n}×" for s, n in top_skins), inline=False)
    embed.add_field(name="Stores logged",
                    value="\n".join(f"<@{uid}> · {n}" for uid, n in per_user), inline=False)
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


# ---------- fix-up commands ----------

@bot.tree.command(name="log", description="Enter today's store by hand (if the screenshot didn't read)")
@app_commands.autocomplete(skin1=skin_autocomplete, skin2=skin_autocomplete,
                           skin3=skin_autocomplete, skin4=skin_autocomplete)
async def log_store(interaction: discord.Interaction, skin1: str, skin2: str, skin3: str, skin4: str):
    names = [bot.resolve_skin(s) for s in (skin1, skin2, skin3, skin4)]
    bad = [s for s, n in zip((skin1, skin2, skin3, skin4), names) if n is None]
    if bad:
        return await interaction.response.send_message(f"I don't know: {', '.join(bad)}", ephemeral=True)
    await interaction.response.send_message(
        f"📝 Logged {interaction.user.display_name}'s store: " + ", ".join(f"**{n}**" for n in names))
    await bot.record_store(interaction.user, today_store_date(), [(n, None) for n in names],
                           channel=interaction.channel)


@bot.tree.command(description="Re-download the Valorant skin list")
@app_commands.default_permissions(manage_guild=True)
async def refreshskins(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    try:
        added = await bot.refresh_skins()
    except Exception as e:
        return await interaction.followup.send(f"❌ Couldn't refresh: {e}")
    await interaction.followup.send(f"✅ Skin list refreshed: {len(bot.skins)} skins ({added:+} since last time)")


if __name__ == "__main__":
    bot.run(TOKEN, root_logger=True)
