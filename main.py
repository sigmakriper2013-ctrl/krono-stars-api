import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("krono_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "KronoStarsBot").strip().lstrip("@")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://sigmakriper2013-ctrl.github.io/krono-stars/").strip()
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if BOT_TOKEN and WEBHOOK_URL:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    f"{TELEGRAM_API}/setWebhook",
                    json={"url": WEBHOOK_URL},
                )
                logger.info("setWebhook response: %s %s", resp.status_code, resp.text)
        except Exception as exc:
            logger.error("setWebhook failed: %s", exc)
    else:
        logger.warning("BOT_TOKEN or WEBHOOK_URL is missing; webhook not set automatically")
    yield


app = FastAPI(lifespan=lifespan)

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

LOCAL_USERS: dict[str, dict[str, Any]] = {}
LOCAL_REFERRALS: dict[str, list[dict[str, Any]]] = {}
LOCAL_WEEK_STARS: dict[str, int] = {}
LOCAL_ALL_STARS: dict[str, int] = {}

DEFAULT_TASKS: list[dict[str, Any]] = [
    {
        "id": 1,
        "icon": "★",
        "title": "Канал Krono Stars",
        "meta": "Без награды • новости и анонсы",
        "reward": 0,
        "time": "Информационно",
        "progress": 0,
        "status": "todo",
        "url": CHANNEL_URL,
    }
]


class TaskCheckPayload(BaseModel):
    task_id: int
    init_data: str = ""
    user_id: str | int | None = None


class WithdrawPayload(BaseModel):
    amount: int
    init_data: str = ""
    user_id: str | int | None = None


def _extract_user_id(init_data: str = "", explicit_user_id: str | int | None = None) -> str:
    if explicit_user_id is not None and str(explicit_user_id).strip():
        return str(explicit_user_id).strip()
    if init_data:
        try:
            parsed = parse_qs(init_data)
            raw_user = (parsed.get("user") or [None])[0]
            if raw_user:
                user_obj = json.loads(raw_user)
                if user_obj.get("id") is not None:
                    return str(user_obj["id"])
        except Exception:
            pass
    return "guest"


def _ensure_user(uid: str, name: str | None = None) -> dict[str, Any]:
    user = LOCAL_USERS.setdefault(
        uid,
        {
            "name": name or (f"User {uid}" if uid != "guest" else "User"),
            "balance": 0,
            "hold": 0,
            "strikes": 0,
        },
    )
    if name:
        user["name"] = name
    return user


def _build_ref_link(uid: str) -> str:
    if uid and uid != "guest":
        return f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    return f"https://t.me/{BOT_USERNAME}"


def _build_local_leaders() -> dict[str, list[dict[str, Any]]]:
    all_rows = [
        {
            "rank": idx + 1,
            "name": LOCAL_USERS.get(uid, {}).get("name", f"User {uid}"),
            "sub": "Участник",
            "stars": stars,
        }
        for idx, (uid, stars) in enumerate(
            sorted(LOCAL_ALL_STARS.items(), key=lambda x: x[1], reverse=True)
        )
        if stars > 0
    ]
    week_rows = [
        {
            "rank": idx + 1,
            "name": LOCAL_USERS.get(uid, {}).get("name", f"User {uid}"),
            "sub": "Неделя",
            "stars": stars,
        }
        for idx, (uid, stars) in enumerate(
            sorted(LOCAL_WEEK_STARS.items(), key=lambda x: x[1], reverse=True)
        )
        if stars > 0
    ]
    return {"all": all_rows, "week": week_rows}


async def send_telegram(method: str, payload: dict[str, Any]) -> None:
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is empty")
        return
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(f"{TELEGRAM_API}/{method}", json=payload)
        if resp.status_code >= 400:
            logger.error("Telegram API error %s: %s", resp.status_code, resp.text)


async def handle_start(chat_id: int, user_id: int, username: str | None, start_param: str | None) -> None:
    uid = str(user_id)
    _ensure_user(uid, username)

    if start_param and start_param.startswith("ref_"):
        ref_owner_id = start_param.removeprefix("ref_").strip()
        if ref_owner_id and ref_owner_id != uid:
            _ensure_user(ref_owner_id)
            refs = LOCAL_REFERRALS.setdefault(ref_owner_id, [])
            if not any(r.get("id") == uid for r in refs):
                refs.append({"id": uid, "name": username or f"User {uid}", "bonus": 0})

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
    return {"ok": True, "service": "krono-stars-api", "bot": BOT_USERNAME}


@app.get("/bootstrap")
async def bootstrap(user_id: str | None = Query(default=None), init_data: str = Query(default="")) -> dict[str, Any]:
    uid = _extract_user_id(init_data=init_data, explicit_user_id=user_id)
    user = _ensure_user(uid)
    refs = LOCAL_REFERRALS.get(uid, []) if uid != "guest" else []
    leaders_data = _build_local_leaders()

    return {
        "balance": int(user.get("balance", 0)),
        "hold": int(user.get("hold", 0)),
        "goal": 3000,
        "user": {
            "strikes": int(user.get("strikes", 0)),
            "ref_link": _build_ref_link(uid),
        },
        "tasks": DEFAULT_TASKS,
        "referrals": refs,
        "referrals_count": len(refs),
        "leaders": leaders_data,
    }


@app.get("/leaders")
async def leaders(period: str = "all") -> dict[str, Any]:
    leaders_data = _build_local_leaders()
    rows = leaders_data.get(period, [])
    return {"period": period, "rows": rows}


@app.post("/tasks/check")
async def check_task(payload: TaskCheckPayload) -> dict[str, Any]:
    uid = _extract_user_id(init_data=payload.init_data, explicit_user_id=payload.user_id)
    _ensure_user(uid)

    if payload.task_id == 1:
        return {
            "status": "done",
            "progress": 100,
            "time": "Без награды",
            "message": "Канал открыт • награда не начисляется",
        }
    return {
        "status": "hold",
        "progress": 50,
        "time": "Холд 48ч • Антифрод",
        "message": f"Задание #{payload.task_id} отправлено на проверку",
    }


@app.post("/withdraw")
async def withdraw(payload: WithdrawPayload) -> dict[str, Any]:
    uid = _extract_user_id(init_data=payload.init_data, explicit_user_id=payload.user_id)
    user = _ensure_user(uid)
    amount = int(payload.amount)
    balance = int(user.get("balance", 0))
    hold = int(user.get("hold", 0))

    if amount < 100:
        return {
            "ok": False,
            "balance": balance,
            "hold": hold,
            "message": "Минимальная сумма вывода — 100 ★",
        }

    if amount > balance:
        return {
            "ok": False,
            "balance": balance,
            "hold": hold,
            "message": "Недостаточно доступных ★ на балансе",
        }

    user["balance"] = balance - amount
    user["hold"] = hold + amount

    return {
        "ok": True,
        "balance": user["balance"],
        "hold": user["hold"],
        "message": f"Заявка на вывод {amount} ★ создана",
    }


@app.post("/webhook")
async def telegram_webhook(request: Request) -> dict[str, bool]:
    update = await request.json()
    logger.info("Incoming update keys: %s", list(update.keys()))

    message = update.get("message")
    if message and isinstance(message.get("text"), str):
        text = message["text"].strip()
        chat_id = message["chat"]["id"]
        from_user = message.get("from") or {}
        user_id = int(from_user.get("id", chat_id))
        username = from_user.get("first_name") or from_user.get("username")

        if text.startswith("/start"):
            parts = text.split(maxsplit=1)
            payload = parts[1].strip() if len(parts) > 1 else None
            await handle_start(chat_id, user_id, username, payload)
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
