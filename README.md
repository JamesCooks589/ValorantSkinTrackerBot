# Valorant Skin Tracker Bot

Reads daily store screenshots posted in a Discord channel, keeps a history of who got which skins, and tracks wishlists.

## Files

| File | What it is |
|---|---|
| `bot.py` | The Discord bot |
| `store_reader.py` | OCR + skin matching (also runs on its own for testing) |
| `db.py` | SQLite storage (creates `tracker.db` on first run) |
| `.env.example` | Config template, copy to `.env` |

## 1. Create the bot in Discord

1. Go to https://discord.com/developers/applications and click **New Application**. Name it whatever you like.
2. Open the **Bot** page:
   - Click **Reset Token**, copy it, and put it in `.env` as `DISCORD_TOKEN`.
   - Under **Privileged Gateway Intents**, turn on **Message Content Intent**. Without it the bot can't see attachments.
3. Open **OAuth2 → URL Generator**:
   - Scopes: `bot` and `applications.commands`
   - Bot permissions: **View Channels**, **Send Messages**, **Read Message History**, **Add Reactions**, **Embed Links**
   - Open the generated URL and add the bot to your server.
4. In Discord, turn on **Developer Mode** (User Settings → Advanced). Then right-click your store channel → **Copy Channel ID** for `STORE_CHANNEL_ID`, and right-click the server icon → **Copy Server ID** for `GUILD_ID`.

## 2. Run it

```
pip install -r requirements.txt
copy .env.example .env      # then fill it in
python bot.py
```

The first start takes a little while because EasyOCR loads its model.

## 3. Using it

Just post the store screenshot in the channel like you already do. The bot reacts:

- 👀 reading it
- ✅ saved
- ❓ couldn't find exactly 4 skins, use `/log` instead
- ⚠️ something broke (check the console)

Posting again on the same day replaces that day's store.

| Command | Does |
|---|---|
| `/want <skin>` | Add a skin to your wishlist and start the timer |
| `/unwant <skin>` | Remove it |
| `/wishlist [user]` | What you're waiting on, and how long |
| `/store [user]` | Most recent store logged |
| `/history <skin>` | Every time a skin showed up, for anyone |
| `/stats` | Most common skins and who's logged the most |
| `/log <4 skins>` | Enter today's store by hand |
| `/refreshskins` | Re-download the skin list (admins only by default) |

When a wanted skin appears in your store, the bot posts how many days you waited.

## Notes

- **Store reset time.** Each screenshot is filed under a store "day" based on `STORE_RESET_UTC_HOUR`. Set it to match the in-game reset, otherwise late-night posts land on the wrong day.
- **New skins.** If a screenshot has a name next to a price that isn't a known skin, the bot refreshes the skin list once (at most hourly) and tries again automatically.
- **Hosting.** Anything that stays on works: your PC while testing, then a small VPS, Railway, Fly.io or a Raspberry Pi. Keep `tracker.db` somewhere that persists.
