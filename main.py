import logging
import os
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://sigmakriper2013-ctrl.github.io/krono-stars/")
CHANNEL_URL = "https://t.me/krono_stars_channel"
SUPPORT_URL = "https://t.me/Krono_Stars_support"
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

RULES_TEXT = (
    "<b>Правила Krono Stars</b>\n\n"
    "1. Переход в канал <code>@krono_stars_channel</code> — информационный, звёзды за него не начисляются.\n"
    "2. Награды за задания и рефералов проходят проверку и холд (антифрод).\n"
    "3. За накрутку, мультиаккаунты и обход проверок начисляются страйки (лимит — 3/3).\n"
    "4. Вывод доступен от 100 ★ при отсутствии нарушений.\n"
    "5. По спорным ситуациям: @Krono_Stars_support"
)

app = FastAPI()
logger = logging.getLogger("krono_bot")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://sigmakriper2013-ctrl.github.io",
        "https://web.telegram.org",
        "*",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

DEFAULT_TASKS = [
    {
        "id": 1,
        "icon": "★",
        "title": "Подписка на канал Krono Stars",
        "meta": "Новости и анонсы",
        "reward": 150,
        "time": "До 1 мин",
        "progress": 0,
        "status": "todo",
        "url": CHANNEL_URL,
    }
]

DEFAULT_LEADERS = {
    "all": [
        {"rank": 1, "name": "KronoLeader", "sub": "Ветеран", "stars": 4200},
        {"rank": 2, "name": "StarHunter", "sub": "Участник", "stars": 2850},
        {"rank": 3, "name": "Nova", "sub": "Участник", "stars": 1900},
    ],
    "week": [
        {"rank": 1, "name": "StarHunter", "sub": "Неделя", "stars": 920},
        {"rank": 2, "name": "KronoLeader", "sub": "Неделя", "stars": 740},
        {"rank": 3, "name": "Nova", "sub": "Неделя", "stars": 510},
    ],
}


class TaskCheckPayload(BaseModel):
    task_id: int
    init_data: str = ""


class WithdrawPayload(BaseModel):
    amount: int
    init_data: str = ""


async def send_telegram(method: str, payload: dict[str, Any]) -> None:
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is empty")
        return
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(f"{TELEGRAM_API}/{method}", json=payload)
        if resp.status_code >= 400:
            logger.error("Telegram API error %s: %s", resp.status_code, resp.text)


async def handle_start(chat_id: int, user_id: int, start_param: str | None) -> None:
    if start_param and start_param.startswith("ref_"):
        ref_owner_id = start_param.removeprefix("ref_")
        if ref_owner_id != str(user_id):
            logger.info("Referral candidate: user=%s ref=%s", user_id, ref_owner_id)

    text = (
        "<b>Krono Stars</b>\n\n"
        "Зарабатывай ★ за задания и приглашения.\n"
        "Канал: @krono_stars_channel\n"
        "Поддержка: @Krono_Stars_support\n\n"
        f"{RULES_TEXT}"
    )

    keyboard = {
        "inline_keyboard": [
            [{"text": "Открыть Krono Stars", "web_app": {"url": WEBAPP_URL}}],
            [
                {"text": "Канал", "url": CHANNEL_URL},
                {"text": "Поддержка", "url": SUPPORT_URL},
            ],
            [{"text": "Правила", "callback_data": "show_rules"}],
        ]
    }

    await send_telegram(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": keyboard,
        },
    )


@app.get("/")
async def root() -> dict[str, Any]:
    return {"ok": True, "service": "krono-stars-api"}


@app.get("/bootstrap")
async def bootstrap() -> dict[str, Any]:
    return {
        "balance": 0,
        "hold": 0,
        "goal": 3000,
        "user": {"strikes": 0, "ref_link": "https://t.me/krono_stars_bot"},
        "tasks": DEFAULT_TASKS,
        "referrals": [],
        "referrals_count": 0,
        "leaders": DEFAULT_LEADERS,
    }


@app.get("/leaders")
async def leaders(period: str = "all") -> dict[str, Any]:
    rows = DEFAULT_LEADERS.get(period, DEFAULT_LEADERS["all"])
    return {"period": period, "rows": rows}


@app.post("/tasks/check")
async def check_task(payload: TaskCheckPayload) -> dict[str, Any]:
    return {
        "status": "hold",
        "progress": 50,
        "time": "Холд 48ч • Антифрод",
        "message": f"Задание #{payload.task_id} отправлено на проверку",
    }


@app.post("/withdraw")
async def withdraw(payload: WithdrawPayload) -> dict[str, Any]:
    return {
        "balance": 0,
        "hold": payload.amount,
        "message": f"Заявка на вывод {payload.amount} ★ создана",
    }


@app.post("/webhook")
async def telegram_webhook(request: Request) -> dict[str, bool]:
    update = await request.json()

    message = update.get("message")
    if message and isinstance(message.get("text"), str):
        text = message["text"].strip()
        chat_id = message["chat"]["id"]
        user_id = message["from"]["id"]
        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            payload = parts[1].strip() if len(parts) > 1 else None
            await handle_start(chat_id, user_id, payload)
        elif text.startswith("/rules"):
            await send_telegram(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": RULES_TEXT,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )

    callback = update.get("callback_query")
    if callback and callback.get("data") == "show_rules":
        chat_id = callback["message"]["chat"]["id"]
        await send_telegram("answerCallbackQuery", {"callback_query_id": callback["id"]})
        await send_telegram(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": RULES_TEXT,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    return {"ok": True}
