import os
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
MINI_APP_URL = os.getenv(
    "MINI_APP_URL",
    "https://sigmakriper2013-ctrl.github.io/krono-stars/",
)
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/krono_stars_channel")
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/krono_stars_support")
BANNER_URL = os.getenv(
    "BANNER_URL",
    "https://raw.githubusercontent.com/sigmakriper2013-ctrl/krono-stars/main/start-banner.jpg",
)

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


async def send_start_message(chat_id: int, user_first_name: str = "друг") -> None:
    if not BOT_TOKEN:
        return

    caption = (
        f"👋 *Привет, {user_first_name}! Добро пожаловать в Krono Stars!*\n\n"
        "⭐ *Зарабатывай звёзды, выполняя задания в Krono Stars!*\n\n"
        "🚀 Выполняй простые задания, приглашай друзей и следи за статусом холда."
    )

    reply_markup = {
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

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "photo": BANNER_URL,
        "caption": caption,
        "parse_mode": "Markdown",
        "reply_markup": reply_markup,
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            json=payload,
        )


@app.post("/webhook/telegram")
async def telegram_webhook(update: dict[str, Any]) -> dict[str, bool]:
    message = update.get("message") or {}
    text = (message.get("text") or "").strip()
    chat = message.get("chat") or {}
    user = message.get("from") or {}

    if text.startswith("/start") and chat.get("id"):
        first_name = user.get("first_name") or "друг"
        await send_start_message(int(chat["id"]), first_name)

    return {"ok": True}


@app.get("/bootstrap")
async def bootstrap(x_telegram_init_data: str = Header(default="")) -> dict[str, Any]:
    # Замени заглушки на реальное чтение пользователя, задач, рефералов и рейтинга из БД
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
