# Social Profile Photo Downloader Bot

A button-driven Python Telegram bot for retrieving public profile pictures. It supports Telegram, Instagram, Threads, TikTok, YouTube, X, Facebook, Reddit, Twitch, Pinterest, and Bluesky. MongoDB stores recent request history; downloaded images are sent to the requester and are not saved in MongoDB.

## Platform support and limits

- **Telegram channels and groups:** use a public `@username`, `t.me` link, or numeric chat ID such as `-100…`. The bot must be able to access the chat. Chat photos are the current photo only.
- **Telegram users:** enter a numeric Telegram user ID. The bot asks which photo number to download, or offers **Download all**. It sends photos in albums, newest first. **My Telegram photos** downloads photos visible to the person using the bot. Telegram's Bot API cannot resolve an arbitrary user's `@username` into a numeric user ID.
- **Instagram, Threads, TikTok, X, Facebook, Reddit, Twitch, Pinterest:** submit a public profile username or profile URL. These adapters read public page metadata; the platforms can block automated requests, and private profiles are not accessed. They can stop working if a platform changes its page.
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

## Bot controls

- `/start` — open the platform menu
- `/help` — show supported inputs and limits
- **Recent requests** — view the latest 10 requests
- **Clear history** — remove your saved request history

Request records expire automatically after `HISTORY_TTL_DAYS` (30 days by default). They contain the requester's Telegram ID, platform, submitted target, result status, and timestamp.
