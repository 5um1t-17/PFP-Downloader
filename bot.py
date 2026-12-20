"""Telegram bot for downloading public social profile photos."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from html.parser import HTMLParser
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import quote, urljoin, urlparse

import httpx
from dotenv import load_dotenv
from pymongo import AsyncMongoClient
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)
logger = logging.getLogger("pfp_bot")
# httpx logs full request URLs at INFO; Telegram API URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
MONGODB_DATABASE = os.getenv("MONGODB_DATABASE", "pfp_downloader").strip()
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
HISTORY_TTL_DAYS = max(1, int(os.getenv("HISTORY_TTL_DAYS", "30")))
MAX_DOWNLOAD_BYTES = 10 * 1024 * 1024
TG_API_ID = os.getenv("TG_API_ID", "").strip()
TG_API_HASH = os.getenv("TG_API_HASH", "").strip()
TG_SESSION = os.getenv("TG_SESSION", "telegram_admin").strip()
TG_SESSION_STRING = os.getenv("TG_SESSION_STRING", "").strip()


class SecretRedactionFilter(logging.Filter):
    """Remove configured credentials from log messages, including formatted errors."""

    def __init__(self, secrets_to_redact: list[str]) -> None:
        super().__init__()
        self.secrets_to_redact = [secret for secret in secrets_to_redact if secret]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        for secret in self.secrets_to_redact:
            message = message.replace(secret, "[REDACTED]")
        record.msg = message
        record.args = ()
        return True


secret_filter = SecretRedactionFilter([BOT_TOKEN, YOUTUBE_API_KEY, MONGODB_URI])
for log_handler in logging.getLogger().handlers:
    log_handler.addFilter(secret_filter)

PLATFORM_NAMES = {
    "telegram": "Telegram",
    "instagram": "Instagram",
    "threads": "Threads",
    "tiktok": "TikTok",
    "youtube": "YouTube",
    "x": "X",
    "facebook": "Facebook",
    "reddit": "Reddit",
    "twitch": "Twitch",
    "pinterest": "Pinterest",
    "bluesky": "Bluesky",
}

PROFILE_DOMAINS = {
    "instagram": ("instagram.com",),
    "threads": ("threads.com", "threads.net"),
    "tiktok": ("tiktok.com",),
    "x": ("x.com", "twitter.com"),
    "facebook": ("facebook.com", "fb.com"),
    "reddit": ("reddit.com", "redd.it"),
    "twitch": ("twitch.tv",),
    "pinterest": ("pinterest.com",),
    "youtube": ("youtube.com",),
}

IMAGE_CDNS = {
    "telegram": ("telesco.pe", "telegram.org"),
    "instagram": ("cdninstagram.com", "fbcdn.net", "fbsbx.com"),
    "threads": ("cdninstagram.com", "fbcdn.net", "fbsbx.com"),
    "tiktok": ("tiktokcdn.com", "tiktokcdn-us.com", "byteimg.com", "byteoversea.com"),
    "x": ("twimg.com",),
    "facebook": ("fbcdn.net", "fbsbx.com"),
    "reddit": ("redditmedia.com", "redditstatic.com", "redd.it"),
    "twitch": ("jtvnw.net", "cloudfront.net"),
    "pinterest": ("pinimg.com",),
    "youtube": ("yt3.ggpht.com", "yt3.googleusercontent.com", "ytimg.com", "googleusercontent.com"),
}


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✈️ Telegram", callback_data="platform:telegram"),
             InlineKeyboardButton("📷 Instagram", callback_data="platform:instagram")],
            [InlineKeyboardButton("🧵 Threads", callback_data="platform:threads"),
             InlineKeyboardButton("🎵 TikTok", callback_data="platform:tiktok")],
            [InlineKeyboardButton("▶️ YouTube", callback_data="platform:youtube"),
             InlineKeyboardButton("𝕏 X", callback_data="platform:x")],
            [InlineKeyboardButton("📘 Facebook", callback_data="platform:facebook"),
             InlineKeyboardButton("👽 Reddit", callback_data="platform:reddit")],
            [InlineKeyboardButton("🟣 Twitch", callback_data="platform:twitch"),
             InlineKeyboardButton("📌 Pinterest", callback_data="platform:pinterest")],
            [InlineKeyboardButton("🦋 Bluesky", callback_data="platform:bluesky")],
            [
                InlineKeyboardButton("🕘 Recent requests", callback_data="action:history"),
                InlineKeyboardButton("❔ Help", callback_data="action:help"),
            ],
            [InlineKeyboardButton("🧹 Clear history", callback_data="action:clear_history")],
        ]
    )


class SocialMetaParser(HTMLParser):
    """Read common profile-image metadata without depending on page CSS."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.image: str | None = None
        self.title: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value for key, value in attrs if value is not None}
        if tag.lower() == "meta":
            key = (values.get("property") or values.get("name") or "").lower()
            if key in {"og:image", "og:image:url", "twitter:image", "twitter:image:src"} and not self.image:
                self.image = values.get("content")
            if key == "og:title" and not self.title:
                self.title = values.get("content")


def _host_is_allowed(host: str, domains: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def parse_public_profile_url(platform: str, value: str) -> str:
    domains = PROFILE_DOMAINS[platform]
    raw = value.strip()
    if raw.startswith("@"):  # Handle-only input
        raw = raw[1:]
    if "://" not in raw and "/" not in raw:
        if not re.fullmatch(r"[\w.-]{1,100}", raw, flags=re.UNICODE):
            raise ValueError(f"Send a {PLATFORM_NAMES[platform]} username or public profile URL.")
        handle = quote(raw, safe="@._-")
        roots = {
            "instagram": f"https://www.instagram.com/{handle}/",
            "threads": f"https://www.threads.com/@{handle}",
            "tiktok": f"https://www.tiktok.com/@{handle}",
            "x": f"https://x.com/{handle}",
            "facebook": f"https://www.facebook.com/{handle}",
            "reddit": f"https://www.reddit.com/user/{handle}/",
            "twitch": f"https://www.twitch.tv/{handle}",
            "pinterest": f"https://www.pinterest.com/{handle}/",
            "youtube": (
                f"https://www.youtube.com/channel/{handle}"
                if re.fullmatch(r"UC[a-zA-Z0-9_-]{20,30}", handle)
                else f"https://www.youtube.com/@{handle}"
            ),
        }
        return roots[platform]
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Send a {PLATFORM_NAMES[platform]} profile URL using HTTP or HTTPS.")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not _host_is_allowed(host, domains):
        raise ValueError(f"Send a {PLATFORM_NAMES[platform]} username or profile URL.")
    parts = [part for part in parsed.path.split("/") if part]
    if platform in {"instagram", "x", "twitch", "pinterest"} and len(parts) != 1:
        raise ValueError("Send a profile page URL, not a post, video, or pin link.")
    if platform in {"threads", "tiktok"} and (not parts or not parts[0].startswith("@") or len(parts) != 1):
        raise ValueError("Send a public profile page URL, not a post link.")
    if platform == "reddit" and (len(parts) < 2 or parts[0].lower() not in {"user", "u"}):
        raise ValueError("Send a Reddit user profile URL such as reddit.com/user/example.")
    if platform == "youtube" and not (
        (len(parts) == 1 and parts[0].startswith("@"))
        or (len(parts) == 2 and parts[0] in {"channel", "user"})
    ):
        raise ValueError("Send a YouTube channel page URL, not a video link.")
    if platform == "facebook" and not parts:
        raise ValueError("Send a Facebook public profile or page URL.")
    return parsed.geturl()


async def get_public_page_photo(platform: str, value: str) -> tuple[bytes, str]:
    profile_url = parse_public_profile_url(platform, value)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
    }
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=headers) as client:
        response = await client.get(profile_url)
        if not _host_is_allowed(response.url.host or "", PROFILE_DOMAINS[platform]):
            raise ValueError("The platform redirected away from its profile site.")
        response.raise_for_status()
        if len(response.content) > 5 * 1024 * 1024:
            raise LookupError("That profile page returned too much data to inspect.")
        parser = SocialMetaParser()
        parser.feed(response.text)
        if not parser.image:
            raise LookupError(
                f"{PLATFORM_NAMES[platform]} did not expose a public profile image for that account. "
                "The profile may be private, require sign-in, or be temporarily blocking requests."
            )
        image_url = urljoin(str(response.url), html.unescape(parser.image))
        image_host = (urlparse(image_url).hostname or "").lower()
        if urlparse(image_url).scheme != "https" or not _host_is_allowed(image_host, IMAGE_CDNS[platform]):
            raise LookupError("The profile page returned an image from an unrecognized image host.")
        image_response = await client.get(image_url)
        image_response.raise_for_status()
        final_image_host = (image_response.url.host or "").lower()
        if not _host_is_allowed(final_image_host, IMAGE_CDNS[platform]):
            raise LookupError("The profile image redirected to an unrecognized host.")
        if not image_response.headers.get("content-type", "").lower().startswith("image/"):
            raise LookupError("The platform did not return a profile image.")
        data = image_response.content
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError("That image is larger than Telegram's 10 MB photo limit.")
        return data, parser.title or f"{PLATFORM_NAMES[platform]} profile"


async def get_unavatar_photo(platform: str, username: str) -> tuple[bytes, str]:
    """Fallback for public usernames when a platform blocks its page/API lookup."""
    handle = username.strip().removeprefix("@").strip()
    if not re.fullmatch(r"[\w.-]{1,100}", handle, flags=re.UNICODE):
        raise ValueError(f"Send a valid {PLATFORM_NAMES[platform]} username.")
    image_url = f"https://unavatar.io/{platform}/{quote(handle, safe='._-')}"
    async with httpx.AsyncClient(
        timeout=25,
        follow_redirects=True,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    ) as client:
        response = await client.get(image_url)
        if response.status_code == 404:
            raise LookupError(f"No public {PLATFORM_NAMES[platform]} profile image was found for @{handle}.")
        if response.status_code == 429:
            raise LookupError(f"The {PLATFORM_NAMES[platform]} avatar lookup is rate-limited. Try again later.")
        response.raise_for_status()
        if not response.headers.get("content-type", "").lower().startswith("image/"):
            raise LookupError(f"No public {PLATFORM_NAMES[platform]} profile image was found for @{handle}.")
        allowed_hosts = IMAGE_CDNS.get(platform, ()) + ("unavatar.io",)
        final_host = (response.url.host or "").lower()
        if not _host_is_allowed(final_host, allowed_hosts):
            raise LookupError("The avatar provider redirected to an unrecognized image host.")
        data = response.content
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError("That image is larger than Telegram's 10 MB photo limit.")
        return data, f"@{handle}"


async def get_instagram_photo(value: str) -> tuple[bytes, str]:
    """Read a profile image from public page metadata without a paid API."""
    profile_url = parse_public_profile_url("instagram", value)
    parts = [part for part in urlparse(profile_url).path.split("/") if part]
    if not parts:
        raise ValueError("Send an Instagram username or profile link.")
    username = parts[0].removeprefix("@")
    try:
        return await get_public_page_photo("instagram", value)
    except (httpx.HTTPError, LookupError):
        raise LookupError(
            f"Instagram did not expose a public profile image for @{username}. "
            "Its free, no-login lookup is currently blocked or unavailable for this profile."
        ) from None


async def get_bluesky_photo(value: str) -> tuple[bytes, str]:
    raw = value.strip()
    if raw.startswith("https://") or raw.startswith("http://"):
        parsed = urlparse(raw)
        if (parsed.hostname or "").lower().removeprefix("www.") != "bsky.app":
            raise ValueError("Send a Bluesky handle or bsky.app profile link.")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 2 or parts[0] != "profile":
            raise ValueError("Send a Bluesky profile URL, not a post link.")
        actor = parts[1]
    else:
        actor = raw.removeprefix("@").strip()
    if not actor or len(actor) > 253:
        raise ValueError("Send a Bluesky handle or profile link.")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        response = await client.get("https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile", params={"actor": actor})
        response.raise_for_status()
        profile = response.json()
        image_url = profile.get("avatar")
        if not image_url:
            raise LookupError("Bluesky has no public profile image for that account.")
        parsed_image = urlparse(image_url)
        if parsed_image.scheme != "https" or parsed_image.hostname != "cdn.bsky.app":
            raise LookupError("Bluesky returned an unrecognized image URL.")
        image_response = await client.get(image_url)
        image_response.raise_for_status()
        if image_response.url.host != "cdn.bsky.app":
            raise LookupError("Bluesky redirected the profile image to an unrecognized host.")
        data = image_response.content
        if not image_response.headers.get("content-type", "").lower().startswith("image/"):
            raise LookupError("Bluesky did not return a profile image.")
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError("That image is larger than Telegram's 10 MB photo limit.")
        return data, profile.get("displayName") or f"@{profile.get('handle', actor)}"


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Main menu", callback_data="action:menu")]])


def instagram_fallback_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Open free web downloader", url="https://instappa.com/instagram-display-picture-downloader/")],
            [InlineKeyboardButton("⬅️ Main menu", callback_data="action:menu")],
        ]
    )


def selection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Download all", callback_data="photos:all")],
            [InlineKeyboardButton("Cancel", callback_data="action:menu")],
        ]
    )


def parse_youtube_identifier(value: str) -> tuple[str, str]:
    """Return (filter, identifier) for official YouTube channels.list lookup."""
    raw = value.strip()
    if re.fullmatch(r"UC[a-zA-Z0-9_-]{20,30}", raw):
        return "id", raw
    if raw.startswith("@") and re.fullmatch(r"@[\w.-]{3,100}", raw, flags=re.UNICODE):
        return "forHandle", raw
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in {"youtube.com", "m.youtube.com", "youtu.be"}:
        raise ValueError("Send a YouTube channel URL, @handle, or channel ID.")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        raise ValueError("I couldn't find a channel in that link. Send a channel URL or @handle.")
    if parts[0].startswith("@"):
        return "forHandle", parts[0]
    if parts[0] == "channel" and len(parts) > 1 and re.fullmatch(r"UC[a-zA-Z0-9_-]{20,30}", parts[1]):
        return "id", parts[1]
    if parts[0] == "user" and len(parts) > 1:
        return "forUsername", parts[1]
    raise ValueError("That looks like a YouTube link, but not a channel link. Send the channel page URL.")


async def get_youtube_photo(value: str) -> tuple[bytes, str]:
    if not YOUTUBE_API_KEY:
        return await get_public_page_photo("youtube", value)
    filter_name, identifier = parse_youtube_identifier(value)
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        response = await client.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet", filter_name: identifier, "key": YOUTUBE_API_KEY},
        )
        response.raise_for_status()
        channels = response.json().get("items", [])
        if not channels:
            raise LookupError("I couldn't find a public YouTube channel for that link or handle.")
        channel = channels[0]
        snippet = channel.get("snippet", {})
        thumbnails = snippet.get("thumbnails", {})
        image_url = next(
            (thumbnails[key].get("url") for key in ("maxres", "high", "medium", "default") if thumbnails.get(key, {}).get("url")),
            None,
        )
        if not image_url:
            raise LookupError("YouTube has no profile image available for that channel yet.")
        image_response = await client.get(image_url)
        image_response.raise_for_status()
        data = image_response.content
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError("That image is larger than Telegram's 10 MB photo limit.")
        return data, snippet.get("title", "YouTube channel")


def parse_telegram_target(value: str) -> str | int:
    raw = value.strip()
    if re.fullmatch(r"-100\d{5,}", raw) or re.fullmatch(r"-\d{5,}", raw):
        return int(raw)
    if re.fullmatch(r"\d{4,}", raw):
        return int(raw)
    if raw.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_]{5,32}", raw):
        return raw
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in {"t.me", "telegram.me"}:
        raise ValueError("Send a Telegram @username, t.me link, or numeric user/chat ID.")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts or parts[0] in {"joinchat", "addstickers", "proxy", "s"}:
        raise ValueError("Send a public Telegram username link such as t.me/example.")
    if parts[0].startswith("+"):
        raise ValueError("Private invite links cannot be used for profile photo lookup. Send a numeric chat ID instead.")
    return "@" + parts[0]


async def download_telegram_file(bot, file_id: str) -> bytes:
    file = await bot.get_file(file_id)
    data = await file.download_as_bytearray()
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError("That image is larger than Telegram's 10 MB photo limit.")
    return bytes(data)


async def get_chat_photo(bot, target: str | int) -> tuple[bytes, str] | None:
    chat = await bot.get_chat(target)
    if not chat.photo:
        return None
    name = chat.title or (f"@{chat.username}" if chat.username else "Telegram chat")
    return await download_telegram_file(bot, chat.photo.big_file_id), name


async def get_telegram_username_photo(bot, target: str) -> tuple[bytes, str]:
    """Resolve public Telegram usernames through the bot API, then public avatar lookup."""
    try:
        photo = await get_chat_photo(bot, target)
        if photo is not None:
            return photo
    except (BadRequest, Forbidden):
        pass
    return await get_unavatar_photo("telegram", target)


async def save_request(context: ContextTypes.DEFAULT_TYPE, user_id: int, platform: str, target: str, status: str) -> None:
    db = context.application.bot_data.get("db")
    if db is None:
        return
    now = datetime.now(timezone.utc)
    try:
        await db.users.update_one(
            {"_id": user_id},
            {"$set": {"last_seen": now}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        await db.requests.insert_one(
            {"user_id": user_id, "platform": platform, "target": target[:200], "status": status, "created_at": now}
        )
    except Exception:
        logger.exception("Could not save request history")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.clear()
    await update.effective_message.reply_text(
        "<b>Profile Photo Downloader</b>\n\nChoose a platform to get started.\n\n"
        "Choose from Telegram, Instagram, Threads, TikTok, YouTube, X, Facebook, Reddit, Twitch, Pinterest, and Bluesky.\n\n"
        "Send a public profile username or link. Some networks limit automated access to public page information.",
        parse_mode="HTML",
        reply_markup=main_keyboard(),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "<b>How it works</b>\n\n"
        "• Telegram channel/group: send a public @username, t.me link, or chat ID such as <code>-100…</code>.\n"
        "• Telegram user: send a public @username or t.me link for the current photo; use a numeric user ID to select from photo history.\n"
        "• Your own Telegram photos: use the button below.\n"
        "• For Instagram, Threads, TikTok, X, Facebook, Reddit, Twitch, and Pinterest, send a public profile username or link.\n"
        "• For YouTube and Bluesky, send a channel/profile URL, handle, or ID.\n\n"
        "Forward a Telegram message to identify its user, group, or channel source. Public profile lookups can be blocked or rate-limited; private profiles are not accessed."
    )
    await update.effective_message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📥 My Telegram photos", callback_data="action:own")],
             [InlineKeyboardButton("⬅️ Main menu", callback_data="action:menu")]]
        ),
    )


async def begin_telegram(update: Update, context: ContextTypes.DEFAULT_TYPE, *, own: bool = False) -> None:
    user_id = update.effective_user.id if own else None
    if own:
        await begin_user_photos(update, context, user_id, "your Telegram account")
        return
    context.user_data["platform"] = "telegram"
    context.user_data.pop("photo_target", None)
    await update.effective_message.reply_text(
        "Send a Telegram @username, public t.me link, or numeric user/chat ID.\n\n"
        "A username can retrieve the current public photo. Enter a user's numeric ID to choose from their photo history. "
        "You can also forward a message from that account here.",
        reply_markup=back_keyboard(),
    )


async def begin_user_photos(update: Update, context: ContextTypes.DEFAULT_TYPE, target_id: int, label: str) -> None:
    photos = await context.bot.get_user_profile_photos(user_id=target_id, offset=0, limit=100)
    if photos.total_count == 0:
        await update.effective_message.reply_text("No Telegram profile photos are available to this bot for that user.", reply_markup=back_keyboard())
        return
    context.user_data["photo_target"] = {"user_id": target_id, "total": photos.total_count}
    context.user_data.pop("platform", None)
    await update.effective_message.reply_text(
        f"I can access <b>{photos.total_count}</b> profile photo(s) for {html.escape(label)}.\n"
        f"Reply with a number from <b>1–{photos.total_count}</b>, or choose all.\n"
        "Photo 1 is the newest.",
        parse_mode="HTML",
        reply_markup=selection_keyboard(),
    )


async def handle_forwarded(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        # Older Telegram message fields are retained as a compatibility fallback.
        forwarded_user = getattr(message, "forward_from", None)
        forwarded_chat = getattr(message, "forward_from_chat", None)
        if forwarded_user is not None:
            await begin_user_photos(update, context, forwarded_user.id, forwarded_user.full_name)
            return
        if forwarded_chat is not None:
            origin_type = "chat"
            source_chat = forwarded_chat
        else:
            await message.reply_text("Telegram hid the original sender. Send a public username or numeric user ID instead.", reply_markup=back_keyboard())
            return
    else:
        origin_type = getattr(origin, "type", "")
        if origin_type == "user":
            sender = origin.sender_user
            label = sender.username and f"@{sender.username}" or sender.full_name
            try:
                await begin_user_photos(update, context, sender.id, label)
            except TelegramError:
                await message.reply_text(
                    "Telegram did not let the bot read this forwarded user's profile photos.", reply_markup=back_keyboard()
                )
            return
        if origin_type == "channel":
            source_chat = origin.chat
        elif origin_type == "chat":
            source_chat = origin.sender_chat
        elif origin_type == "hidden_user":
            await message.reply_text(
                "Telegram hid the original sender, so I can't resolve their photo from this forward. "
                "Send their public @username or numeric user ID instead.",
                reply_markup=back_keyboard(),
            )
            return
        else:
            await message.reply_text("I couldn't identify the source of that forwarded message.", reply_markup=back_keyboard())
            return

    label = getattr(source_chat, "title", None) or getattr(source_chat, "username", None) or "forwarded chat"
    source_photo = getattr(source_chat, "photo", None)
    try:
        if source_photo is not None:
            data = await download_telegram_file(context.bot, source_photo.big_file_id)
            photo = (data, label)
        else:
            target = getattr(source_chat, "username", None) or source_chat.id
            try:
                photo = await get_chat_photo(context.bot, target)
            except (BadRequest, Forbidden):
                photo = None
            if photo is None and getattr(source_chat, "username", None):
                photo = await get_unavatar_photo("telegram", source_chat.username)
        if photo is None:
            raise LookupError("Telegram did not provide a profile photo for that forwarded chat.")
        data, title = photo
        await message.reply_photo(BytesIO(data), caption=f"Telegram profile photo — {title}")
        await save_request(context, update.effective_user.id, "telegram", f"forward:{label}", "success")
        await message.reply_text("Done. Choose another platform or action:", reply_markup=main_keyboard())
    except (LookupError, ValueError, BadRequest, Forbidden) as exc:
        await message.reply_text(str(exc), reply_markup=back_keyboard())
    except TelegramError:
        logger.exception("Unable to download the forwarded chat photo")
        await message.reply_text("Telegram couldn't retrieve that forwarded chat photo.", reply_markup=back_keyboard())


async def send_selected_user_photo(update: Update, context: ContextTypes.DEFAULT_TYPE, index: int) -> None:
    state = context.user_data.get("photo_target")
    if not state:
        await update.effective_message.reply_text("Start a Telegram photo lookup first.", reply_markup=main_keyboard())
        return
    total = state["total"]
    if index < 1 or index > total:
        await update.effective_message.reply_text(f"Choose a number from 1 to {total}, or choose all.", reply_markup=selection_keyboard())
        return
    try:
        mtproto = context.application.bot_data.get("mtproto_client")
        logger.info("Telegram profile selection started: index=%s mtproto_connected=%s", index, mtproto is not None)
        if mtproto is not None:
            from telethon import functions, types
            entity = await mtproto.get_entity(state["user_id"])
            current_profile_photo = getattr(entity, "photo", None)
            current_has_video = bool(getattr(current_profile_photo, "has_video", False))
            logger.info("MTProto target resolved: has_profile_photo=%s has_video=%s photo_id=%s", current_profile_photo is not None, current_has_video, getattr(current_profile_photo, "photo_id", None))
            photos = await mtproto(functions.photos.GetUserPhotosRequest(
                user_id=entity, offset=0, max_id=0, limit=100
            ))
            candidates = photos.photos
            if current_has_video and current_profile_photo:
                current_id = getattr(current_profile_photo, "photo_id", None)
                candidates = [p for p in candidates if p.id == current_id] or candidates
            logger.info("MTProto profile records returned: count=%s candidate_count=%s video_records=%s", len(photos.photos), len(candidates), sum(bool(getattr(p, "video_sizes", None)) for p in candidates))
            video_record = next((p for p in candidates if getattr(p, "video_sizes", None)), None)
            if video_record:
                video_size = max(video_record.video_sizes, key=lambda item: getattr(item, "size", 0))
                logger.info("Profile video metadata found: variants=%s selected_type=%s selected_bytes=%s", len(video_record.video_sizes), video_size.type, video_size.size)
                location = types.InputPhotoFileLocation(
                    id=video_record.id,
                    access_hash=video_record.access_hash,
                    file_reference=video_record.file_reference,
                    thumb_size=video_size.type,
                )
                video = await mtproto.download_file(location, file_size=video_size.size)
                if not video:
                    raise RuntimeError("Telegram reported a profile video but returned no video bytes.")
                logger.info("Profile video downloaded: bytes=%s", len(video))
                await update.effective_message.reply_video(BytesIO(video), caption="Telegram profile video")
                logger.info("Profile video sent to requesting chat")
                await save_request(context, update.effective_user.id, "telegram", f"user:{state['user_id']} video", "success")
                context.user_data.pop("photo_target", None)
                await update.effective_message.reply_text("Done. Choose another platform or action:", reply_markup=main_keyboard())
                return
            if current_has_video:
                raise RuntimeError("Telegram says this profile has a video, but the admin account could not retrieve the MPEG-4 media. No still image was sent.")
            logger.info("No Telegram profile video was returned; using Bot API photo fallback")
        photo_page = await context.bot.get_user_profile_photos(user_id=state["user_id"], offset=index - 1, limit=1)
        if not photo_page.photos:
            await update.effective_message.reply_text("That photo is no longer available.", reply_markup=back_keyboard())
            return
        size = photo_page.photos[0][-1]
        data = await download_telegram_file(context.bot, size.file_id)
        await update.effective_message.reply_photo(BytesIO(data), caption=f"Telegram profile photo {index} of {total}")
    except Exception as exc:
        logger.exception("Could not retrieve or send selected Telegram profile media (%s)", type(exc).__name__)
        await update.effective_message.reply_text(f"Telegram couldn't retrieve or send that profile media ({type(exc).__name__}). Check service logs and try again.", reply_markup=back_keyboard())
        return
    await save_request(context, update.effective_user.id, "telegram", f"user:{state['user_id']} photo:{index}", "success")
    context.user_data.pop("photo_target", None)
    await update.effective_message.reply_text("Done. Choose another platform or action:", reply_markup=main_keyboard())


async def send_all_user_photos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    state = context.user_data.get("photo_target")
    if not state:
        await update.effective_message.reply_text("Start a Telegram photo lookup first.", reply_markup=main_keyboard())
        return
    total = state["total"]
    await update.effective_message.reply_text(f"Downloading {total} profile photo(s)…")
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_DOCUMENT)
    sent = 0
    videos_sent = 0
    photos_sent = 0
    try:
        mtproto = context.application.bot_data.get("mtproto_client")
        mtproto_photos = []
        if mtproto is not None:
            from telethon import functions
            entity = await mtproto.get_entity(state["user_id"])
            mtproto_result = await mtproto(functions.photos.GetUserPhotosRequest(
                user_id=entity, offset=0, max_id=0, limit=min(total, 100)
            ))
            mtproto_photos = mtproto_result.photos
            logger.info("Bulk Telegram lookup: requested=%s mtproto_records=%s video_records=%s", total, len(mtproto_photos), sum(bool(getattr(p, "video_sizes", None)) for p in mtproto_photos))
        for offset in range(0, total, 10):
            page = await context.bot.get_user_profile_photos(
                user_id=state["user_id"], offset=offset, limit=min(10, total - offset)
            )
            media = []
            for local_index, photo_group in enumerate(page.photos):
                absolute_index = offset + local_index
                mt_photo = mtproto_photos[absolute_index] if absolute_index < len(mtproto_photos) else None
                video_sizes = getattr(mt_photo, "video_sizes", None) or [] if mt_photo else []
                if video_sizes and mtproto is not None:
                    from telethon import types
                    video_size = max(video_sizes, key=lambda item: getattr(item, "size", 0))
                    location = types.InputPhotoFileLocation(
                        id=mt_photo.id, access_hash=mt_photo.access_hash,
                        file_reference=mt_photo.file_reference, thumb_size=video_size.type,
                    )
                    video = await mtproto.download_file(location, file_size=video_size.size)
                    if not video:
                        logger.error("Bulk lookup: video download empty at profile index %s", absolute_index + 1)
                        continue
                    await update.effective_message.reply_video(
                        BytesIO(video), caption=f"Telegram profile video {absolute_index + 1}"
                    )
                    videos_sent += 1
                    sent += 1
                    logger.info("Bulk lookup: sent video index=%s bytes=%s", absolute_index + 1, len(video))
                    await asyncio.sleep(0.5)
                    continue
                data = await download_telegram_file(context.bot, photo_group[-1].file_id)
                media.append(InputMediaPhoto(BytesIO(data)))
                photos_sent += 1
            if len(media) == 1:
                await update.effective_message.reply_photo(media[0].media, caption=f"Telegram profile photo {offset + 1}")
            elif media:
                await update.effective_message.reply_media_group(media)
                await asyncio.sleep(1)
            sent += len(media)
        if sent == 0:
            await update.effective_message.reply_text("No profile photos were available to download.")
        else:
            await save_request(context, update.effective_user.id, "telegram", f"user:{state['user_id']} all ({sent})", "success")
            await update.effective_message.reply_text(f"Sent {sent} profile item(s): {videos_sent} video(s), {photos_sent} photo(s).", reply_markup=main_keyboard())
    except TelegramError:
        logger.exception("Telegram failed while sending the profile photo album")
        await save_request(context, update.effective_user.id, "telegram", f"user:{state['user_id']} all ({sent})", "partial" if sent else "error")
        await update.effective_message.reply_text(
            f"Telegram stopped the upload after {sent} photo(s). Please try again later.", reply_markup=main_keyboard()
        )
    finally:
        context.user_data.pop("photo_target", None)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.effective_message.text or "").strip()
    photo_state = context.user_data.get("photo_target")
    if photo_state:
        if text.lower() == "all":
            await send_all_user_photos(update, context)
            return
        if text.isdecimal():
            await send_selected_user_photo(update, context, int(text))
            return
        await update.effective_message.reply_text(
            f"Reply with a number from 1 to {photo_state['total']}, or choose all.", reply_markup=selection_keyboard()
        )
        return

    platform = context.user_data.get("platform")
    if not platform:
        await update.effective_message.reply_text("Choose a platform first:", reply_markup=main_keyboard())
        return
    await update.effective_message.reply_text("Looking up that profile photo…")
    try:
        if platform == "telegram":
            target = parse_telegram_target(text)
            if isinstance(target, int) and target > 0:
                photos = await context.bot.get_user_profile_photos(user_id=target, offset=0, limit=1)
                if photos.total_count:
                    await begin_user_photos(update, context, target, f"user {target}")
                    return
            if isinstance(target, str):
                result = await get_telegram_username_photo(context.bot, target)
            else:
                result = await get_chat_photo(context.bot, target)
            if result is None:
                raise LookupError("That Telegram chat has no profile photo, or the bot cannot access it.")
            data, title = result
            await update.effective_message.reply_photo(BytesIO(data), caption=f"Telegram profile photo — {title}")
            await save_request(context, update.effective_user.id, "telegram", str(target), "success")
        elif platform == "youtube":
            data, title = await get_youtube_photo(text)
            await update.effective_message.reply_photo(BytesIO(data), caption=f"YouTube channel photo — {title}")
            await save_request(context, update.effective_user.id, "youtube", text, "success")
        elif platform == "bluesky":
            data, title = await get_bluesky_photo(text)
            await update.effective_message.reply_photo(BytesIO(data), caption=f"Bluesky profile photo — {title}")
            await save_request(context, update.effective_user.id, "bluesky", text, "success")
        elif platform == "instagram":
            data, title = await get_instagram_photo(text)
            await update.effective_message.reply_photo(BytesIO(data), caption=f"Instagram profile photo — {title}")
            await save_request(context, update.effective_user.id, "instagram", text, "success")
        elif platform in PROFILE_DOMAINS:
            data, title = await get_public_page_photo(platform, text)
            await update.effective_message.reply_photo(BytesIO(data), caption=f"{PLATFORM_NAMES[platform]} profile photo — {title}")
            await save_request(context, update.effective_user.id, platform, text, "success")
        else:
            raise ValueError("Choose a supported platform from the menu.")
        context.user_data.pop("platform", None)
        await update.effective_message.reply_text("Done. Choose another platform or action:", reply_markup=main_keyboard())
    except (ValueError, LookupError, RuntimeError) as exc:
        await save_request(context, update.effective_user.id, platform, text, "unavailable")
        if platform == "instagram" and isinstance(exc, LookupError):
            await update.effective_message.reply_text(str(exc), reply_markup=instagram_fallback_keyboard())
        else:
            await update.effective_message.reply_text(str(exc), reply_markup=back_keyboard())
    except (BadRequest, Forbidden) as exc:
        logger.info("Provider rejected lookup: %s", exc)
        await save_request(context, update.effective_user.id, platform, text, "unavailable")
        if platform == "telegram":
            message = (
                "Telegram returned <b>Chat not found</b>. An @username can identify a public channel or group, "
                "but the Bot API can't look up an arbitrary person's profile by username. For a person, send their "
                "numeric Telegram user ID; the bot must also be able to access that user. For a channel or group, "
                "check the public @username/chat ID and add the bot if needed."
            )
        else:
            message = "That platform couldn't provide the profile photo. The profile may be private or its public page may block automated requests."
        await update.effective_message.reply_text(message, parse_mode="HTML", reply_markup=back_keyboard())
    except (httpx.HTTPError, TelegramError) as exc:
        logger.warning("Provider request failed: %s", exc)
        await save_request(context, update.effective_user.id, platform, text, "error")
        await update.effective_message.reply_text("The platform request failed. Please try again in a moment.", reply_markup=back_keyboard())
    except Exception:
        logger.exception("Unexpected lookup error")
        await save_request(context, update.effective_user.id, platform, text, "error")
        await update.effective_message.reply_text("Something went wrong. Please try again later.", reply_markup=back_keyboard())


async def show_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    db = context.application.bot_data.get("db")
    if db is None:
        await update.effective_message.reply_text("Request history is unavailable until MongoDB is configured.", reply_markup=back_keyboard())
        return
    rows = await db.requests.find({"user_id": user_id}).sort("created_at", -1).limit(10).to_list(length=10)
    if not rows:
        body = "No recent requests yet."
    else:
        lines = ["<b>Your recent requests</b>"]
        for row in rows:
            when = row["created_at"].astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            lines.append(f"• {html.escape(row['platform'].title())} · {html.escape(row['target'])} · {html.escape(row['status'])} · {when}")
        body = "\n".join(lines)
    await update.effective_message.reply_text(body, parse_mode="HTML", reply_markup=back_keyboard())


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    action = query.data or ""
    if action == "action:menu":
        context.user_data.clear()
        await query.message.reply_text("Choose a platform:", reply_markup=main_keyboard())
    elif action == "action:help":
        await help_command(update, context)
    elif action == "action:history":
        await show_history(update, context)
    elif action == "action:clear_history":
        db = context.application.bot_data.get("db")
        if db is None:
            await query.message.reply_text("MongoDB is not configured.", reply_markup=back_keyboard())
        else:
            result = await db.requests.delete_many({"user_id": update.effective_user.id})
            await query.message.reply_text(f"Cleared {result.deleted_count} saved request(s).", reply_markup=back_keyboard())
    elif action == "action:own":
        try:
            await begin_telegram(update, context, own=True)
        except TelegramError:
            logger.exception("Could not load own profile photos")
            await query.message.reply_text("Telegram could not load your profile photos right now.", reply_markup=back_keyboard())
    elif action.startswith("platform:"):
        platform = action.split(":", 1)[1]
        if platform in PLATFORM_NAMES:
            context.user_data.clear()
            if platform == "telegram":
                await begin_telegram(update, context)
            else:
                context.user_data["platform"] = platform
                prompt = (
                    "Send a YouTube channel URL, @handle, or channel ID."
                    if platform == "youtube"
                    else "Send a public profile @username or profile URL."
                )
                if platform == "bluesky":
                    prompt = "Send a Bluesky handle or bsky.app profile link."
                await query.message.reply_text(prompt, reply_markup=back_keyboard())
    elif action == "photos:all":
        await send_all_user_photos(update, context)


async def post_init(application: Application) -> None:
    if TG_API_ID and TG_API_HASH:
        from telethon import TelegramClient
        if TG_SESSION_STRING:
            from telethon.sessions import StringSession
            session = StringSession(TG_SESSION_STRING)
        else:
            session = None
            logger.warning("TG_SESSION_STRING is missing. Telegram video lookup is disabled; set the secret in Render.")
        if session is not None:
            client = TelegramClient(session, int(TG_API_ID), TG_API_HASH)
            await client.connect()
            if await client.is_user_authorized():
                application.bot_data["mtproto_client"] = client
                logger.info("Connected Telegram MTProto session")
            else:
                await client.disconnect()
                logger.warning("MTProto session is not authorized. Run authorize_telegram.py first")
    elif TG_API_ID or TG_API_HASH:
        logger.warning("Set both TG_API_ID and TG_API_HASH to enable video profile lookup")
    if not MONGODB_URI:
        logger.warning("MONGODB_URI is missing; request history will be disabled")
        return
    client = AsyncMongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)
    await client.admin.command("ping")
    db = client[MONGODB_DATABASE]
    await db.requests.create_index("created_at", expireAfterSeconds=HISTORY_TTL_DAYS * 86400)
    await db.requests.create_index([("user_id", 1), ("created_at", -1)])
    application.bot_data["mongo_client"] = client
    application.bot_data["db"] = db
    logger.info("Connected to MongoDB database %s", MONGODB_DATABASE)


async def post_shutdown(application: Application) -> None:
    mtproto = application.bot_data.get("mtproto_client")
    if mtproto is not None:
        await mtproto.disconnect()
    client = application.bot_data.get("mongo_client")
    if client is not None:
        await client.close()


def build_telegram_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in the Render Environment settings.")
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CallbackQueryHandler(callbacks))
    application.add_handler(MessageHandler(filters.FORWARDED, handle_forwarded))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    return application


def main() -> None:
    application = build_telegram_application()
    logger.info("Starting profile photo bot")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
