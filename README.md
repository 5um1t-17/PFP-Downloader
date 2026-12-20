# Social Profile Photo Downloader Bot

A button-driven Python Telegram bot for retrieving public profile pictures. It supports Telegram, Instagram, Threads, TikTok, YouTube, X, Facebook, Reddit, Twitch, Pinterest, and Bluesky. MongoDB stores recent request history; downloaded images are sent to the requester and are not saved in MongoDB.

## Platform support and limits

- **Telegram channels and groups:** use a public `@username`, `t.me` link, or numeric chat ID such as `-100…`. The bot must be able to access the chat. Chat photos are the current photo only.
- **Telegram users:** enter a public `@username` or t.me link for the current profile photo. Enter a numeric user ID to choose from accessible profile history or download all. Forward a message from a user, group, or channel to look up its photo when Telegram exposes the source.
- **Instagram:** submit a public username or profile URL. The bot tries public page metadata without an API key. Instagram often blocks automated no-login requests, so a public profile may not resolve in the bot; if that happens, it offers a link to a free third-party web downloader. The bot does not ask for Instagram credentials.
- **Threads, TikTok, X, Facebook, Reddit, Twitch, Pinterest:** submit a public profile username or profile URL. These adapters read public page metadata; the platforms can block automated requests, and private profiles are not accessed. They can stop working if a platform changes its page.
- **YouTube:** submit a channel link, `@handle`, or channel ID. Works without an API key by reading public channel page metadata. Set `YOUTUBE_API_KEY` to use the official API instead; this is more reliable for resolving handles.
- **Bluesky:** submit a handle or `bsky.app/profile/...` link. Uses Bluesky's public profile API.

## Setup

1. Install Python 3.11 or newer.
2. Create a Telegram bot with [@BotFather](https://t.me/BotFather) and copy its token.
3. Create a MongoDB database using MongoDB Atlas or a local MongoDB server, then copy the connection URI.
4. Copy `.env.example` to `.env` and fill in the credentials. `YOUTUBE_API_KEY` is optional. MongoDB is required for request history; downloads still work without it.
5. Install dependencies and start the bot:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   python bot.py
   ```

### Enable Telegram video profile lookups

The Bot API only exposes profile photos. To let the bot retrieve video avatars, configure an admin Telegram account's MTProto session. Create an API ID and hash at [my.telegram.org](https://my.telegram.org), set `TG_API_ID` and `TG_API_HASH` in `.env`, and keep `TG_SESSION` set to the same value on the bot service. Install requirements, then run `python authorize_telegram.py` once in a secure terminal and complete Telegram's phone, login-code, and two-step-verification prompts. This creates the session file. Store that file securely and persist it across deploys, or the service will lose authorization. Never commit or share the session file. Restart the bot after authorization. If an avatar has no accessible video media, the bot falls back to the available profile photo.

## Deploy on Render Free

Use a **Web Service** rather than a Background Worker. The web service receives Telegram updates through a webhook and binds to Render's assigned port.

- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn web:app --host 0.0.0.0 --port $PORT`
- **Health Check Path:** `/healthz`

In the Render service's **Environment** settings, add `TELEGRAM_BOT_TOKEN` and `MONGODB_URI` (plus `YOUTUBE_API_KEY` if desired). Render automatically provides `RENDER_EXTERNAL_URL`, which `web.py` uses to register the Telegram webhook. No webhook URL or webhook secret needs to be added. Do not run `python bot.py` as the Render start command; that starts polling and does not open Render's required HTTP port.

Render Free web services spin down after 15 minutes without inbound traffic and take about a minute to wake when the next request arrives. A bot that receives no messages for a while can sleep, so its first update after idle may be delayed. [Render free instance limits](https://render.com/docs/free)

## Bot controls

- `/start` — open the platform menu
- `/help` — show supported inputs and limits
- **Recent requests** — view the latest 10 requests
- **Clear history** — remove your saved request history

Request records expire automatically after `HISTORY_TTL_DAYS` (30 days by default). They contain the requester's Telegram ID, platform, submitted target, result status, and timestamp.
