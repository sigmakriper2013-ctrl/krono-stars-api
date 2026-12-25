import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHANNEL_REF = os.getenv("CHANNEL_REF", "@krono_stars_channel")
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
DB_PATH = os.getenv("DB_PATH", "krono_stars.db")

app = FastAPI(title="Krono Stars API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 0,
                streak INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                reward INTEGER NOT NULL,
                url TEXT NOT NULL,
                channel_ref TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_tasks (
                user_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                PRIMARY KEY (user_id, task_id)
            );
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                delta INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        existing = conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()["c"]
        if existing == 0:
            conn.executemany(
                "INSERT INTO tasks (id, title, reward, url, channel_ref) VALUES (?, ?, ?, ?, ?)",
                [
                    (1, "Подписка на Krono Stars Канал", 100, "https://t.me/krono_stars_channel", CHANNEL_REF),
                    (99, "Тестовое задание", 0, "", CHANNEL_REF),
                ],
            )


@app.on_event("startup")
def on_startup() -> None:
    init_db()


def resolve_user_id(x_user_id: Optional[str]) -> int:
    if not x_user_id or not x_user_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid X-User-Id")
    user_id = int(x_user_id)
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id, balance, streak) VALUES (?, 0, 0)", (user_id,))
    return user_id


class TaskActionRequest(BaseModel):
    task_id: int


class BalanceGrantRequest(BaseModel):
    user_id: int
    delta: int


async def check_channel_subscription(chat_ref: str, user_id: int) -> tuple[bool, str]:
    if not BOT_TOKEN:
        return False, "bot_check_error:missing_bot_token"
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember"
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(url, params={"chat_id": chat_ref, "user_id": user_id})
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if not resp.is_success or not data.get("ok"):
        desc = str(data.get("description") or f"HTTP {resp.status_code}")
        return False, f"bot_check_error:{desc}"
    status = (data.get("result") or {}).get("status")
    if status in {"creator", "administrator", "member"}:
        return True, "ok"
    if status == "restricted" and (data.get("result") or {}).get("is_member"):
        return True, "ok"
    return False, "not_subscribed"
@app.get("/bootstrap")
def bootstrap(x_user_id: Optional[str] = Header(default=None)):
    user_id = resolve_user_id(x_user_id)
    with get_db() as conn:
        user = conn.execute("SELECT balance, streak FROM users WHERE user_id = ?", (user_id,)).fetchone()
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.reward, t.url, COALESCE(ut.status, 'available') AS status
            FROM tasks t
            LEFT JOIN user_tasks ut ON ut.task_id = t.id AND ut.user_id = ?
            ORDER BY t.id ASC
            """,
            (user_id,),
        ).fetchall()
        history = [
            {"title": r["title"], "reward": r["reward"]}
            for r in rows
            if r["status"] == "done" and r["reward"] > 0
        ]
    return {
        "user_id": user_id,
        "is_admin": user_id in ADMIN_IDS,
        "balance": user["balance"],
        "streak": user["streak"],
        "tasks": [dict(r) for r in rows],
        "history": history,
    }


@app.post("/tasks/start")
def start_task(body: TaskActionRequest, x_user_id: Optional[str] = Header(default=None)):
    user_id = resolve_user_id(x_user_id)
    with get_db() as conn:
        current = conn.execute(
            "SELECT status FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (user_id, body.task_id),
        ).fetchone()
        if current and current["status"] == "done":
            return {"status": "done"}
        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status) VALUES (?, ?, 'pending')
            ON CONFLICT(user_id, task_id) DO UPDATE SET status = 'pending'
            """,
            (user_id, body.task_id),
        )
    return {"status": "pending"}


@app.post("/tasks/check")
async def check_task(body: TaskActionRequest, x_user_id: Optional[str] = Header(default=None)):
    user_id = resolve_user_id(x_user_id)
    with get_db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (body.task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        ut = conn.execute(
            "SELECT status FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (user_id, body.task_id),
        ).fetchone()
        if ut and ut["status"] == "done":
            bal = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()["balance"]
            return {"status": "done", "balance": bal}

    chat_ref = (task["channel_ref"] or CHANNEL_REF).strip()
    subscribed, reason = await check_channel_subscription(chat_ref, user_id)
    if not subscribed:
        if reason.startswith("bot_check_error:"):
            detail = reason.split(":", 1)[1]
            msg = "Бот не может проверить канал: добавьте его в админы и проверьте CHANNEL_REF"
            if user_id in ADMIN_IDS:
                msg = f"{msg} ({detail})"
            return {"status": "pending", "code": "bot_error", "message": msg}
        return {
            "status": "pending",
            "code": "not_subscribed",
            "message": "Подписка не найдена — подпишитесь на канал и нажмите «Проверить»",
        }

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status) VALUES (?, ?, 'done')
            ON CONFLICT(user_id, task_id) DO UPDATE SET status = 'done'
            """,
            (user_id, body.task_id),
        )
        reward = max(0, int(task["reward"] or 0))
        conn.execute(
            "UPDATE users SET balance = balance + ? WHERE user_id = ?",
            (reward, user_id),
        )
        balance = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()["balance"]
    return {
        "status": "done",
        "balance": balance,
        "message": "Отмечено (без награды)" if reward == 0 else None,
    }


@app.get("/admin/users/{target_user_id}")
def admin_get_user(target_user_id: int, x_user_id: Optional[str] = Header(default=None)):
    admin_id = resolve_user_id(x_user_id)
    if admin_id not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id, balance, streak) VALUES (?, 0, 0)", (target_user_id,))
        user = conn.execute("SELECT user_id, balance, streak FROM users WHERE user_id = ?", (target_user_id,)).fetchone()
        done_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM user_tasks WHERE user_id = ? AND status = 'done'",
            (target_user_id,),
        ).fetchone()["c"]
    return {"user_id": user["user_id"], "balance": user["balance"], "streak": user["streak"], "completed_count": done_cnt}


@app.post("/admin/balance")
def admin_grant_balance(body: BalanceGrantRequest, x_user_id: Optional[str] = Header(default=None)):
    admin_id = resolve_user_id(x_user_id)
    if admin_id not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id, balance, streak) VALUES (?, 0, 0)", (body.user_id,))
        cur = conn.execute("SELECT balance FROM users WHERE user_id = ?", (body.user_id,)).fetchone()["balance"]
        next_bal = max(0, cur + body.delta)
        conn.execute("UPDATE users SET balance = ? WHERE user_id = ?", (next_bal, body.user_id))
        conn.execute(
            "INSERT INTO audit_log (admin_id, user_id, delta, balance_after, created_at) VALUES (?, ?, ?, ?, ?)",
            (admin_id, body.user_id, body.delta, next_bal, datetime.now(timezone.utc).isoformat()),
        )
    return {"user_id": body.user_id, "balance": next_bal}


@app.get("/admin/audit")
def admin_audit(x_user_id: Optional[str] = Header(default=None)):
    admin_id = resolve_user_id(x_user_id)
    if admin_id not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    with get_db() as conn:
        rows = conn.execute(
            "SELECT user_id, delta, balance_after, created_at FROM audit_log ORDER BY id DESC LIMIT 30"
        ).fetchall()
    return [dict(r) for r in rows]
