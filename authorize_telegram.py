"""Create the admin MTProto session used for Telegram video-avatar lookups."""

import asyncio
import os

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.sessions import StringSession


async def main() -> None:
    load_dotenv()
    api_id = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    session = os.getenv("TG_SESSION", "telegram_admin").strip()
    if not api_id or not api_hash:
        raise SystemExit("Set TG_API_ID and TG_API_HASH in .env first (from my.telegram.org).")

    client = TelegramClient(session, int(api_id), api_hash)
    await client.start()
    me = await client.get_me()
    print(f"Authorized session for Telegram account {me.id}.")
    print(f"Session file created for TG_SESSION={session!r}. Keep it private and persistent.")
    print("Private TG_SESSION_STRING value for Render (store as a secret environment variable):")
    print(StringSession.save(client.session))
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
