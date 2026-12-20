import logging
import os
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("krono-stars")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MINI_APP_URL = os.getenv(
    "MINI_APP_URL",
    "https://sigmakriper2013-ctrl.github.io/krono-stars/",
).strip()
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/krono_stars_channel").strip()
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/krono_stars_support").strip()
BANNER_URL = os.getenv(
    "BANNER_URL",
    "https://raw.githubusercontent.com/sigmakriper2013-ctrl/krono-stars/main/start-banner.jpg",
).strip()

app = FastAPI(title="Krono Stars API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class TaskCheckPayload(BaseModel):
    task_id: int
    init_data: str = ""


class WithdrawPayload(BaseModel):
    amount: int
    init_data: str = ""


def _build_start_markup() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": "🚀 Открыть Krono Stars",
                    "web_app": {"url": MINI_APP_URL},
                }
            ],
            [
                {"text": "📢 Наш канал", "url": CHANNEL_URL},
                {"text": "👥 Поддержка", "url": SUPPORT_URL},
            ],
        ]
    }


async def send_start_message(chat_id: int, user_first_name: str = "друг") -> None:
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is empty in environment variables")
        return

    safe_name = (user_first_name or "друг").replace("<", "").replace(">", "")
    caption = (
        f"👋 <b>Привет, {safe_name}! Добро пожаловать в Krono Stars!</b>\n\n"
        "⭐ <b>Зарабатывай звёзды, выполняя задания в Krono Stars!</b>\n\n"
        "🚀 Выполняй простые задания, приглашай друзей и следи за статусом холда."
    )
    reply_markup = _build_start_markup()
    base_api = f"https://api.telegram.org/bot{BOT_TOKEN}"

    async with httpx.AsyncClient(timeout=20.0) as client:
        if BANNER_URL:
            photo_resp = await client.post(
                f"{base_api}/sendPhoto",
                json={
                    "chat_id": chat_id,
                    "photo": BANNER_URL,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": reply_markup,
                },
            )
            logger.info("sendPhoto status=%s body=%s", photo_resp.status_code, photo_resp.text)
            if photo_resp.status_code == 200 and photo_resp.json().get("ok"):
                return

        msg_resp = await client.post(
            f"{base_api}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": caption,
                "parse_mode": "HTML",
                "reply_markup": reply_markup,
                "disable_web_page_preview": True,
            },
        )
        logger.info("sendMessage fallback status=%s body=%s", msg_resp.status_code, msg_resp.text)


@app.get("/health")
async def health() -> dict[str, bool]:
    return {"ok": True}


@app.post("/webhook/telegram")
async def telegram_webhook(update: dict[str, Any]) -> dict[str, bool]:
    logger.info("Incoming update keys: %s", list(update.keys()))
    message = update.get("message") or update.get("edited_message") or {}
    text = (message.get("text") or "").strip()
    chat = message.get("chat") or {}
    user = message.get("from") or {}

    if text.startswith("/start") and chat.get("id") is not None:
        first_name = user.get("first_name") or "друг"
        await send_start_message(int(chat["id"]), first_name)

    return {"ok": True}


@app.get("/bootstrap")
async def bootstrap(x_telegram_init_data: str = Header(default="")) -> dict[str, Any]:
    _ = x_telegram_init_data
    return {
        "user": {
            "strikes": 0,
            "ref_link": "https://t.me/krono_stars_bot",
        },
        "balance": 0,
        "hold": 0,
        "goal": 3000,
        "level": "Новичок",
        "tasks": [],
        "referrals": [],
        "referrals_count": 0,
        "leaders": {
            "all": [],
            "week": [],
        },
    }


@app.get("/leaders")
async def leaders(period: str = "all") -> dict[str, Any]:
    _ = period
    return {"rows": []}


@app.post("/tasks/check")
async def check_task(payload: TaskCheckPayload) -> dict[str, Any]:
    return {
        "task_id": payload.task_id,
        "status": "hold",
        "progress": 50,
        "time": "Холд 48ч • Антифрод",
        "message": "Задание отправлено на проверку",
    }


@app.post("/withdraw")
async def withdraw(payload: WithdrawPayload) -> dict[str, Any]:
    if payload.amount < 100:
        raise HTTPException(status_code=400, detail="Минимальная сумма вывода — 100 ★")
    return {
        "message": f"Заявка на вывод {payload.amount} ★ создана",
    }
