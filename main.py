import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

import httpx
import psycopg
from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from psycopg.rows import dict_row
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("krono_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "KronoStarsBot").strip().lstrip("@")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://sigmakriper2013-ctrl.github.io/krono-stars/").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

CHANNEL_URL = "https://t.me/krono_stars_channel"
SUPPORT_URL = "https://t.me/Krono_Stars_support"
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

GIFT_TIERS: dict[int, dict[str, str]] = {
    15: {"code": "gift_15", "title": "Подарок 15 ★ (сердечко / мини)"},
    25: {"code": "gift_25", "title": "Подарок 25 ★"},
    50: {"code": "gift_50", "title": "Подарок 50 ★"},
    100: {"code": "gift_100", "title": "Подарок 100 ★"},
}

RULES_TEXT = (
    "<b>Правила Krono Stars</b>\n\n"
    "1. Переход в канал <code>@krono_stars_channel</code> — информационный, звёзды за него не начисляются.\n"
    "2. Награды за задания и рефералов проходят проверку и холд (антифрод).\n"
    "3. За накрутку, мультиаккаунты и обход проверок начисляются страйки (лимит — 3/3).\n"
    "4. Доступные пакеты вывода подарками: 15, 25, 50 и 100 ★ (при отсутствии нарушений).\n"
    "5. По спорным ситуациям: @Krono_Stars_support"
)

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


def _db_dsn() -> str:
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    return DATABASE_URL.replace("postgres://", "postgresql://", 1)


def db_connect() -> psycopg.Connection[Any]:
    return psycopg.connect(_db_dsn(), autocommit=False, row_factory=dict_row)


def init_db() -> None:
    if not DATABASE_URL:
        logger.warning("DATABASE_URL is missing; DB tables were not initialized")
        return
    with db_connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT 'User',
                    balance INTEGER NOT NULL DEFAULT 0,
                    hold INTEGER NOT NULL DEFAULT 0,
                    strikes INTEGER NOT NULL DEFAULT 0,
                    total_earned INTEGER NOT NULL DEFAULT 0,
                    tasks_done INTEGER NOT NULL DEFAULT 0,
                    stars_week INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS referrals (
                    owner_id TEXT NOT NULL,
                    ref_user_id TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT 'User',
                    bonus INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (owner_id, ref_user_id)
                );

                CREATE TABLE IF NOT EXISTS withdrawals (
                    id BIGSERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL DEFAULT 'gift',
                    gift_code TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'hold',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
        conn.commit()
    logger.info("Neon PostgreSQL tables verified")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        init_db()
    except Exception as exc:
        logger.error("init_db failed: %s", exc)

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


class TaskCheckPayload(BaseModel):
    task_id: int
    init_data: str = ""
    user_id: str | int | None = None


class WithdrawPayload(BaseModel):
    amount: int
    kind: str = "gift"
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


def _build_ref_link(uid: str) -> str:
    if uid and uid != "guest":
        return f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
    return f"https://t.me/{BOT_USERNAME}"


def _ensure_user_db(conn: psycopg.Connection[Any], uid: str, name: str | None = None) -> dict[str, Any]:
    default_name = name or (f"User {uid}" if uid != "guest" else "User")
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO users (user_id, name)
            VALUES (%s, %s)
            ON CONFLICT (user_id) DO UPDATE
                SET name = CASE
                    WHEN %s::text IS NOT NULL THEN EXCLUDED.name
                    ELSE users.name
                END
            RETURNING user_id, name, balance, hold, strikes, total_earned, tasks_done, stars_week
            """,
            (uid, default_name, name),
        )
        row = cur.fetchone()
    if row:
        return dict(row)
    return {
        "user_id": uid,
        "name": default_name,
        "balance": 0,
        "hold": 0,
        "strikes": 0,
        "total_earned": 0,
        "tasks_done": 0,
        "stars_week": 0,
    }


def _fetch_referrals(conn: psycopg.Connection[Any], uid: str) -> list[dict[str, Any]]:
    if uid == "guest":
        return []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT ref_user_id AS id, name, bonus
            FROM referrals
            WHERE owner_id = %s
            ORDER BY created_at DESC
            """,
            (uid,),
        )
        return [dict(r) for r in cur.fetchall()]


def _fetch_history(conn: psycopg.Connection[Any], uid: str, limit: int = 20) -> list[dict[str, Any]]:
    if uid == "guest":
        return []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, kind, gift_code, amount, status, created_at
            FROM withdrawals
            WHERE user_id = %s
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (uid, limit),
        )
        rows = []
        for r in cur.fetchall():
            item = dict(r)
            if item.get("created_at") is not None:
                item["created_at"] = item["created_at"].isoformat()
            rows.append(item)
        return rows


def _fetch_leaders(conn: psycopg.Connection[Any]) -> dict[str, list[dict[str, Any]]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT name, total_earned AS stars
            FROM users
            WHERE user_id <> 'guest' AND total_earned > 0
            ORDER BY total_earned DESC, created_at ASC
            LIMIT 50
            """
        )
        all_rows = [
            {"rank": idx + 1, "name": r["name"], "sub": "Участник", "stars": int(r["stars"])}
            for idx, r in enumerate(cur.fetchall())
        ]

        cur.execute(
            """
            SELECT name, stars_week AS stars
            FROM users
            WHERE user_id <> 'guest' AND stars_week > 0
            ORDER BY stars_week DESC, created_at ASC
            LIMIT 50
            """
        )
        week_rows = [
            {"rank": idx + 1, "name": r["name"], "sub": "Неделя", "stars": int(r["stars"])}
            for idx, r in enumerate(cur.fetchall())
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
    with db_connect() as conn:
        _ensure_user_db(conn, uid, username)

        if start_param and start_param.startswith("ref_"):
            ref_owner_id = start_param.removeprefix("ref").lstrip("_").strip()
            if ref_owner_id and ref_owner_id != uid:
                _ensure_user_db(conn, ref_owner_id)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO referrals (owner_id, ref_user_id, name, bonus)
                        VALUES (%s, %s, %s, 0)
                        ON CONFLICT (owner_id, ref_user_id) DO NOTHING
                        """,
                        (ref_owner_id, uid, username or f"User {uid}"),
                    )
        conn.commit()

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
    with db_connect() as conn:
        user = _ensure_user_db(conn, uid)
        refs = _fetch_referrals(conn, uid)
        history = _fetch_history(conn, uid)
        leaders_data = _fetch_leaders(conn)
        conn.commit()

    gift_tiers = [
        {"amount": amt, "code": info["code"], "title": info["title"]}
        for amt, info in sorted(GIFT_TIERS.items())
    ]

    return {
        "balance": int(user.get("balance", 0)),
        "hold": int(user.get("hold", 0)),
        "goal": 3000,
        "gift_tiers": gift_tiers,
        "user": {
            "id": uid,
            "name": user.get("name", "User"),
            "strikes": int(user.get("strikes", 0)),
            "total_earned": int(user.get("total_earned", 0)),
            "tasks_done": int(user.get("tasks_done", 0)),
            "ref_link": _build_ref_link(uid),
        },
        "tasks": DEFAULT_TASKS,
        "referrals": refs,
        "referrals_count": len(refs),
        "history": history,
        "leaders": leaders_data,
    }


@app.get("/leaders")
async def leaders(period: str = "all") -> dict[str, Any]:
    with db_connect() as conn:
        leaders_data = _fetch_leaders(conn)
        conn.commit()
    rows = leaders_data.get(period, [])
    return {"period": period, "rows": rows}


@app.post("/tasks/check")
async def check_task(payload: TaskCheckPayload) -> dict[str, Any]:
    uid = _extract_user_id(init_data=payload.init_data, explicit_user_id=payload.user_id)
    with db_connect() as conn:
        _ensure_user_db(conn, uid)
        conn.commit()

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
    amount = int(payload.amount)

    tier = GIFT_TIERS.get(amount)
    if not tier:
        return {
            "ok": False,
            "message": "Доступные фиксированные подарки: 15, 25, 50 или 100 ★",
        }

    with db_connect() as conn:
        user = _ensure_user_db(conn, uid)
        balance = int(user.get("balance", 0))
        hold = int(user.get("hold", 0))
        strikes = int(user.get("strikes", 0))

        if strikes >= 3:
            conn.rollback()
            return {
                "ok": False,
                "balance": balance,
                "hold": hold,
                "message": "Вывод недоступен: достигнут лимит страйков (3/3)",
            }

        if amount > balance:
            conn.rollback()
            return {
                "ok": False,
                "balance": balance,
                "hold": hold,
                "message": "Недостаточно доступных ★ на балансе",
            }

        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE users
                SET balance = balance - %s, hold = hold + %s
                WHERE user_id = %s AND balance >= %s
                RETURNING balance, hold
                """,
                (amount, amount, uid, amount),
            )
            updated = cur.fetchone()
            if not updated:
                conn.rollback()
                return {
                    "ok": False,
                    "balance": balance,
                    "hold": hold,
                    "message": "Недостаточно доступных ★ на балансе",
                }

            cur.execute(
                """
                INSERT INTO withdrawals (user_id, kind, gift_code, amount, status)
                VALUES (%s, %s, %s, %s, 'hold')
                RETURNING id, status
                """,
                (uid, payload.kind or "gift", tier["code"], amount),
            )
            req_row = cur.fetchone()
        conn.commit()

    return {
        "ok": True,
        "request_id": req_row["id"] if req_row else None,
        "gift_code": tier["code"],
        "status": "hold",
        "balance": int(updated["balance"]),
        "hold": int(updated["hold"]),
        "message": f"Заявка на {tier['title']} создана (в холде)",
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
