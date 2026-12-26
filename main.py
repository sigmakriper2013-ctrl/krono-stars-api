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
_admin_raw = ",".join(
    part for part in (os.getenv("ADMIN_IDS", ""), os.getenv("ADMIN_CHAT_ID", "")) if part
)
ADMIN_IDS = {
    int(x.strip())
    for x in _admin_raw.split(",")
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
                streak INTEGER NOT NULL DEFAULT 0,
                referrer_id INTEGER,
                ref_earned INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                reward INTEGER NOT NULL DEFAULT 0,
                url TEXT NOT NULL,
                channel_ref TEXT NOT NULL,
                is_own INTEGER NOT NULL DEFAULT 0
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
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
        if "referrer_id" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN referrer_id INTEGER")
        if "ref_earned" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN ref_earned INTEGER NOT NULL DEFAULT 0")

        tcols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
        if "is_own" not in tcols:
            conn.execute("ALTER TABLE tasks ADD COLUMN is_own INTEGER NOT NULL DEFAULT 0")

        if conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"] == 0:
            conn.execute(
                "INSERT INTO tasks (id, title, reward, url, channel_ref, is_own) VALUES (?, ?, ?, ?, ?, ?)",
                (1, "Krono Stars Канал", 0, "https://t.me/krono_stars_channel", CHANNEL_REF, 1),
            )
        else:
            conn.execute("UPDATE tasks SET reward = 0, is_own = 1 WHERE id = 1")
            conn.execute("DELETE FROM tasks WHERE id != 1 AND title = 'Партнёрский канал'")


@app.on_event("startup")
def on_startup() -> None:
    init_db()


def resolve_user_id(x_user_id: Optional[str]) -> int:
    if not x_user_id or not x_user_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid X-User-Id")
    user_id = int(x_user_id)
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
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
    if status == "restricted" and bool((data.get("result") or {}).get("is_member")):
        return True, "ok"
    return False, "not_subscribed"
@app.get("/bootstrap")
def bootstrap(x_user_id: Optional[str] = Header(default=None)):
    user_id = resolve_user_id(x_user_id)
    with get_db() as conn:
        user = conn.execute(
            "SELECT balance, streak, ref_earned FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.reward, t.url, t.is_own, COALESCE(ut.status, 'available') AS status
            FROM tasks t
            LEFT JOIN user_tasks ut ON ut.task_id = t.id AND ut.user_id = ?
            ORDER BY t.id ASC
            """,
            (user_id,),
        ).fetchall()
        ref_count = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE referrer_id = ?",
            (user_id,),
        ).fetchone()["n"]

        leaders_rows = conn.execute(
            "SELECT user_id, balance FROM users WHERE balance > 0 ORDER BY balance DESC, user_id ASC LIMIT 20"
        ).fetchall()
        leaderboard = [
            {"rank": idx + 1, "user_id": r["user_id"], "balance": r["balance"]}
            for idx, r in enumerate(leaders_rows)
        ]
        my_rank = next((item["rank"] for item in leaderboard if item["user_id"] == user_id), None)

        admin_stats = None
        if user_id in ADMIN_IDS:
            admin_stats = {
                "users": conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"],
                "done": conn.execute("SELECT COUNT(*) AS n FROM user_tasks WHERE status = 'done'").fetchone()["n"],
            }

    history = [
        {"title": r["title"], "reward": r["reward"], "is_own": r["is_own"]}
        for r in rows
        if r["status"] == "done"
    ]
    return {
        "user_id": user_id,
        "is_admin": user_id in ADMIN_IDS,
        "balance": user["balance"],
        "streak": user["streak"],
        "ref_count": ref_count,
        "ref_earned": user["ref_earned"],
        "tasks": [dict(r) for r in rows],
        "history": history,
        "leaderboard": leaderboard,
        "my_rank": my_rank,
        "admin_stats": admin_stats,
    }


@app.post("/tasks/start")
def start_task(body: TaskActionRequest, x_user_id: Optional[str] = Header(default=None)):
    user_id = resolve_user_id(x_user_id)
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status) VALUES (?, ?, 'pending')
            ON CONFLICT(user_id, task_id) DO UPDATE SET
                status = CASE WHEN status = 'done' THEN 'done' ELSE 'pending' END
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
            msg = "Бот не в админах канала или неверный CHANNEL_REF"
            if user_id in ADMIN_IDS:
                msg = f"{msg} ({detail})"
            return {"status": "pending", "message": msg}
        return {"status": "pending", "message": "Подписка не подтверждена"}

    reward = 0 if task["is_own"] else max(0, int(task["reward"] or 0))
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status) VALUES (?, ?, 'done')
            ON CONFLICT(user_id, task_id) DO UPDATE SET status = 'done'
            """,
            (user_id, body.task_id),
        )
        if reward > 0:
            conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (reward, user_id))
            ref_id = conn.execute("SELECT referrer_id FROM users WHERE user_id = ?", (user_id,)).fetchone()["referrer_id"]
            cut = int(reward * 0.15)
            if ref_id and cut > 0:
                conn.execute(
                    "UPDATE users SET balance = balance + ?, ref_earned = ref_earned + ? WHERE user_id = ?",
                    (cut, cut, ref_id),
                )
        balance = conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,)).fetchone()["balance"]

    return {
        "status": "done",
        "balance": balance,
        "message": "Канал открыт (без награды)" if reward == 0 else f"Начислено +{reward} ★",
    }


@app.get("/admin/users/{target_user_id}")
def admin_get_user(target_user_id: int, x_user_id: Optional[str] = Header(default=None)):
    if resolve_user_id(x_user_id) not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (target_user_id,))
        user = conn.execute(
            "SELECT user_id, balance, streak, ref_earned FROM users WHERE user_id = ?",
            (target_user_id,),
        ).fetchone()
        done_cnt = conn.execute(
            "SELECT COUNT(*) AS n FROM user_tasks WHERE user_id = ? AND status = 'done'",
            (target_user_id,),
        ).fetchone()["n"]
    return {**dict(user), "completed_count": done_cnt}


@app.post("/admin/balance")
def admin_grant_balance(body: BalanceGrantRequest, x_user_id: Optional[str] = Header(default=None)):
    admin_id = resolve_user_id(x_user_id)
    if admin_id not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (body.user_id,))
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
    if resolve_user_id(x_user_id) not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    with get_db() as conn:
        rows = conn.execute(
            "SELECT user_id, delta, balance_after, created_at FROM audit_log ORDER BY id DESC LIMIT 25"
        ).fetchall()
    return [dict(r) for r in rows]
