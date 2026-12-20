"""FastAPI entrypoint for deploying the Telegram bot as a Render web service."""

from __future__ import annotations

import logging
import os
import secrets
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from telegram import Update
from telegram.ext import Application

from bot import build_telegram_application, post_init, post_shutdown

logger = logging.getLogger("pfp_bot.web")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    application = build_telegram_application()
    app.state.telegram_application = application
    await application.initialize()
    try:
        await post_init(application)
        await application.start()

        # Render sets this automatically for Web Services; no webhook URL env is needed.
        external_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
        if not external_url.startswith("https://"):
            raise RuntimeError("RENDER_EXTERNAL_URL is missing; deploy this entrypoint as a Render Web Service.")
        webhook_url = external_url.rstrip("/") + "/telegram-webhook"
        webhook_secret = secrets.token_urlsafe(32)
        await application.bot.set_webhook(url=webhook_url, secret_token=webhook_secret)
        app.state.telegram_webhook_secret = webhook_secret
        logger.info("Telegram webhook registered")
        yield
    finally:
        if application.running:
            await application.stop()
        await post_shutdown(application)
        await application.shutdown()


app = FastAPI(lifespan=lifespan)


@app.get("/")
@app.get("/healthz")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.head("/")
@app.head("/healthz")
async def health_check_head() -> None:
    # Some uptime monitors issue HEAD even when configured for an HTTP check.
    return None


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request) -> dict[str, bool]:
    application: Application | None = getattr(request.app.state, "telegram_application", None)
    expected_secret: str | None = getattr(request.app.state, "telegram_webhook_secret", None)
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if application is None or expected_secret is None:
        raise HTTPException(status_code=503, detail="Bot is starting")
    if not secrets.compare_digest(supplied_secret, expected_secret):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    try:
        payload = await request.json()
        update = Update.de_json(payload, application.bot)
    except Exception as exc:
        logger.info("Rejected invalid Telegram update: %s", exc)
        raise HTTPException(status_code=400, detail="Invalid Telegram update") from exc
    await application.update_queue.put(update)
    return {"ok": True}
