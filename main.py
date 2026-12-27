import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHANNEL_REF = os.getenv("CHANNEL_REF", "@krono_stars_channel").strip()
ADMIN_HANDLE = os.getenv("ADMIN_HANDLE", "@Tretyi23").strip()
DB_PATH = os.getenv("DB_PATH", "krono_stars.db").strip()
MINI_APP_URL = os.getenv(
    "MINI_APP_URL",
    "https://sigmakriper2013-ctrl.github.io/krono-stars/",
).strip()

_admin_raw = ",".join(
    p for p in (os.getenv("ADMIN_IDS", ""), os.getenv("ADMIN_CHAT_ID", "")) if p
)
ADMIN_IDS = {int(x.strip()) for x in _admin_raw.split(",") if x.strip().isdigit()}

app = FastAPI(title="Krono Stars API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@app.on_event("startup")
def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 0,
                hold INTEGER NOT NULL DEFAULT 0,
                streak INTEGER NOT NULL DEFAULT 0,
                referrer_id INTEGER,
                ref_bonus INTEGER NOT NULL DEFAULT 0,
                last_seen INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                reward INTEGER NOT NULL DEFAULT 0,
                url TEXT NOT NULL,
                channel_ref TEXT NOT NULL,
                is_own INTEGER NOT NULL DEFAULT 0,
                unsub_penalty INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS user_tasks (
                user_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                reward_paid INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, task_id)
            );
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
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

        task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "unsub_penalty" not in task_cols:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN unsub_penalty INTEGER NOT NULL DEFAULT 1"
            )

        ut_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(user_tasks)").fetchall()
        }
        if "reward_paid" not in ut_cols:
            conn.execute(
                "ALTER TABLE user_tasks ADD COLUMN reward_paid INTEGER NOT NULL DEFAULT 0"
            )

        if conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"] == 0:
            conn.execute(
                """
                INSERT INTO tasks (id, title, reward, url, channel_ref, is_own, unsub_penalty)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    "Подписка на Krono Stars Канал",
                    0,
                    "https://t.me/krono_stars_channel",
                    CHANNEL_REF,
                    1,
                    1,
                ),
            )
        else:
            conn.execute("UPDATE tasks SET reward = 0, is_own = 1 WHERE id = 1")


@app.get("/")
def root():
    return {"status": "ok", "service": "Krono Stars API"}


def resolve_user(x_user_id: Optional[str]) -> int:
    if not x_user_id or not x_user_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid user_id")
    uid = int(x_user_id)
    now = int(time.time())
    with db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, last_seen) VALUES (?, ?)",
            (uid, now),
        )
        conn.execute("UPDATE users SET last_seen = ? WHERE user_id = ?", (now, uid))
    return uid


class TaskReq(BaseModel):
    task_id: int


class WithdrawReq(BaseModel):
    amount: int


class SetBalReq(BaseModel):
    user_id: int
    balance: int


async def is_member(ref: str, user_id: int) -> tuple[bool, str]:
    if not BOT_TOKEN:
        return False, "missing_bot_token"
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember",
            params={"chat_id": ref, "user_id": user_id},
        )
    data = (
        resp.json()
        if resp.headers.get("content-type", "").startswith("application/json")
        else {}
    )
    if not resp.is_success or not data.get("ok"):
        return False, str(data.get("description") or resp.status_code)
    status = (data.get("result") or {}).get("status")
    ok = status in {"creator", "administrator", "member"} or (
        status == "restricted"
        and bool((data.get("result") or {}).get("is_member"))
    )
    return ok, "ok" if ok else "not_subscribed"


async def tg_send_message(
    chat_id: int, text: str, reply_markup: Optional[dict] = None
) -> None:
    if not BOT_TOKEN:
        print("TG_ERR: BOT_TOKEN is empty")
        return
    payload: dict = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json=payload,
            )
        if not resp.is_success:
            print("TG_ERR:", resp.status_code, resp.text)
    except Exception as exc:
        print("TG_ERR_EXC:", repr(exc))


@app.post("/webhook")
async def telegram_webhook(request: Request):
    try:
        update = await request.json()
    except Exception as exc:
        print("WEBHOOK_JSON_ERR:", repr(exc))
        return {"ok": True}

    message = update.get("message") or update.get("edited_message")
    if not message:
        return {"ok": True}

    chat_id = (message.get("chat") or {}).get("id")
    user = message.get("from") or {}
    user_id = user.get("id")
    text = (message.get("text") or "").strip()

    if not chat_id or not user_id:
        return {"ok": True}

    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        ref_id = None
        if len(parts) > 1 and parts[1].startswith("ref_"):
            raw_ref = parts[1][4:].strip()
            if raw_ref.isdigit() and int(raw_ref) != int(user_id):
                ref_id = int(raw_ref)

        now = int(time.time())
        with db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, last_seen, referrer_id) VALUES (?, ?, ?)",
                (int(user_id), now, ref_id),
            )
            conn.execute(
                "UPDATE users SET last_seen = ? WHERE user_id = ?",
                (now, int(user_id)),
            )

        welcome = (
            "Krono Stars · Winter Edition\n\n"
            "Зарабатывай ★ за задания и приглашения.\n"
            "Рефералка: 15% с дохода друга (в холд 48ч).\n"
            "Канал: @krono_stars_channel\n"
            "Поддержка: @Krono_Stars_support"
        )
        if MINI_APP_URL.startswith("https://"):
            reply_markup: Optional[dict] = {
                "inline_keyboard": [
                    [
                        {"text": "Канал ↗", "url": "https://t.me/krono_stars_channel"},
                        {"text": "Поддержка ↗", "url": "https://t.me/Krono_Stars_support"},
                    ],
                    [
                        {"text": "Открыть Krono Stars", "web_app": {"url": MINI_APP_URL}},
                    ],
                ]
            }
        else:
            print("MINI_APP_URL_INVALID:", repr(MINI_APP_URL))
            reply_markup = {
                "inline_keyboard": [
                    [
                        {"text": "Канал ↗", "url": "https://t.me/krono_stars_channel"},
                        {"text": "Поддержка ↗", "url": "https://t.me/Krono_Stars_support"},
                    ],
                ]
            }
        await tg_send_message(chat_id, welcome, reply_markup=reply_markup)

    return {"ok": True}
@app.get("/bootstrap")
def bootstrap(x_user_id: Optional[str] = Header(default=None)):
    uid = resolve_user(x_user_id)
    with db() as conn:
        user = conn.execute(
            "SELECT balance, hold, streak, ref_bonus FROM users WHERE user_id = ?",
            (uid,),
        ).fetchone()
        tasks = conn.execute(
            """
            SELECT
                t.id,
                t.title,
                t.reward,
                t.url,
                t.is_own,
                t.unsub_penalty,
                COALESCE(ut.status, 'available') AS status
            FROM tasks t
            LEFT JOIN user_tasks ut ON ut.task_id = t.id AND ut.user_id = ?
            ORDER BY t.id ASC
            """,
            (uid,),
        ).fetchall()
        refs = [
            dict(r)
            for r in conn.execute(
                "SELECT user_id, ref_bonus AS earned FROM users WHERE referrer_id = ?",
                (uid,),
            )
        ]
        wds = [
            dict(r)
            for r in conn.execute(
                "SELECT id, amount, status, created_at FROM withdrawals WHERE user_id = ? ORDER BY id DESC LIMIT 10",
                (uid,),
            )
        ]
        lb = [
            dict(r)
            for r in conn.execute(
                "SELECT user_id, balance FROM users WHERE balance > 0 ORDER BY balance DESC LIMIT 20"
            )
        ]
    return {
        "user_id": uid,
        "is_admin": uid in ADMIN_IDS,
        "admin_handle": ADMIN_HANDLE,
        **dict(user),
        "tasks": [dict(r) for r in tasks],
        "referrals": refs,
        "withdrawals": wds,
        "leaderboard": lb,
    }


@app.get("/leaderboard")
def leaderboard(period: str = "all"):
    with db() as conn:
        if period == "week":
            cutoff = int(time.time()) - 7 * 86400
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT user_id, balance FROM users WHERE balance > 0 AND last_seen >= ? ORDER BY balance DESC LIMIT 20",
                    (cutoff,),
                )
            ]
        else:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT user_id, balance FROM users WHERE balance > 0 ORDER BY balance DESC LIMIT 20"
                )
            ]
    return {"period": period, "items": rows}


@app.post("/tasks/start")
def start_task(body: TaskReq, x_user_id: Optional[str] = Header(default=None)):
    uid = resolve_user(x_user_id)
    with db() as conn:
        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status, reward_paid, updated_at)
            VALUES (?, ?, 'pending', 0, ?)
            ON CONFLICT(user_id, task_id) DO UPDATE SET
                status = CASE WHEN status IN ('done', 'revoked') THEN status ELSE 'pending' END,
                updated_at = excluded.updated_at
            """,
            (uid, body.task_id, int(time.time())),
        )
    return {"status": "pending"}


@app.post("/tasks/check")
async def check_task(body: TaskReq, x_user_id: Optional[str] = Header(default=None)):
    uid = resolve_user(x_user_id)
    with db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (body.task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
    ok, reason = await is_member(task["channel_ref"] or CHANNEL_REF, uid)
    if not ok:
        msg = (
            f"Подписка не подтверждена ({reason})"
            if uid in ADMIN_IDS
            else "Подписка не подтверждена"
        )
        return {"status": "pending", "message": msg}

    reward = 0 if task["is_own"] else max(0, int(task["reward"] or 0))
    with db() as conn:
        prev = conn.execute(
            "SELECT status FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (uid, body.task_id),
        ).fetchone()
        already_done = bool(prev and prev["status"] == "done")

        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status, reward_paid, updated_at)
            VALUES (?, ?, 'done', ?, ?)
            ON CONFLICT(user_id, task_id) DO UPDATE SET
                status = 'done',
                reward_paid = CASE
                    WHEN user_tasks.status = 'done' THEN user_tasks.reward_paid
                    ELSE excluded.reward_paid
                END,
                updated_at = excluded.updated_at
            """,
            (uid, body.task_id, reward, int(time.time())),
        )
        if reward > 0 and not already_done:
            conn.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                (reward, uid),
            )
            ref_id = conn.execute(
                "SELECT referrer_id FROM users WHERE user_id = ?", (uid,)
            ).fetchone()["referrer_id"]
            cut = int(reward * 0.15)
            if ref_id and cut > 0:
                conn.execute(
                    "UPDATE users SET balance = balance + ?, ref_bonus = ref_bonus + ? WHERE user_id = ?",
                    (cut, cut, ref_id),
                )
    return {
        "status": "done",
        "message": "Канал открыт (без награды)" if reward == 0 else f"Начислено +{reward} ★",
    }


@app.post("/tasks/verify-unsub")
async def verify_unsub(body: TaskReq, x_user_id: Optional[str] = Header(default=None)):
    uid = resolve_user(x_user_id)
    with db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (body.task_id,)).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        ut = conn.execute(
            "SELECT status, reward_paid FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (uid, body.task_id),
        ).fetchone()
    if not ut or ut["status"] != "done":
        return {"status": "skipped", "penalty": 0}

    ok, _ = await is_member(task["channel_ref"] or CHANNEL_REF, uid)
    if ok:
        return {"status": "subscribed", "penalty": 0}

    penalty = max(1, int(task["unsub_penalty"] or 1))
    now_iso = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        updated = conn.execute(
            """
            UPDATE user_tasks
            SET status = 'revoked', updated_at = ?
            WHERE user_id = ? AND task_id = ? AND status = 'done'
            """,
            (int(time.time()), uid, body.task_id),
        )
        if updated.rowcount == 0:
            return {"status": "skipped", "penalty": 0}

        cur_bal = conn.execute(
            "SELECT balance FROM users WHERE user_id = ?", (uid,)
        ).fetchone()["balance"]
        new_bal = max(0, cur_bal - penalty)
        actual_delta = new_bal - cur_bal
        conn.execute(
            "UPDATE users SET balance = ? WHERE user_id = ?",
            (new_bal, uid),
        )
        conn.execute(
            """
            INSERT INTO audit_log (admin_id, user_id, delta, balance_after, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (0, uid, actual_delta, new_bal, now_iso),
        )
    return {
        "status": "revoked",
        "penalty": abs(actual_delta),
        "balance": new_bal,
        "message": f"Обнаружена отписка: списано {abs(actual_delta)} ★",
    }


@app.post("/withdrawals")
def create_withdrawal(body: WithdrawReq, x_user_id: Optional[str] = Header(default=None)):
    uid = resolve_user(x_user_id)
    if body.amount < 3000:
        raise HTTPException(status_code=400, detail="Минимум для вывода 3000 ★")
    with db() as conn:
        bal = conn.execute(
            "SELECT balance FROM users WHERE user_id = ?", (uid,)
        ).fetchone()["balance"]
        if bal < body.amount:
            raise HTTPException(status_code=400, detail="Недостаточно звёзд")
        conn.execute(
            "UPDATE users SET balance = balance - ?, hold = hold + ? WHERE user_id = ?",
            (body.amount, body.amount, uid),
        )
        conn.execute(
            "INSERT INTO withdrawals (user_id, amount, status, created_at) VALUES (?, ?, 'pending', ?)",
            (uid, body.amount, datetime.now(timezone.utc).isoformat()),
        )
    return {"message": "Заявка на вывод создана"}


@app.get("/admin/stats")
def admin_stats(x_user_id: Optional[str] = Header(default=None)):
    if resolve_user(x_user_id) not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    cutoff = int(time.time()) - 300
    with db() as conn:
        online = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE last_seen >= ?", (cutoff,)
        ).fetchone()["n"]
        total = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        pending = [
            dict(r)
            for r in conn.execute(
                "SELECT id, user_id, amount FROM withdrawals WHERE status = 'pending' ORDER BY id DESC LIMIT 10"
            )
        ]
    return {"online_5m": online, "total_users": total, "pending": pending}


@app.get("/admin/users/{target}")
def admin_user(target: str, x_user_id: Optional[str] = Header(default=None)):
    if resolve_user(x_user_id) not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not target.isdigit():
        raise HTTPException(status_code=404, detail="Укажите числовой user_id")
    tid = int(target)
    with db() as conn:
        user = conn.execute(
            "SELECT user_id, balance FROM users WHERE user_id = ?", (tid,)
        ).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        done = conn.execute(
            "SELECT COUNT(*) AS n FROM user_tasks WHERE user_id = ? AND status = 'done'",
            (tid,),
        ).fetchone()["n"]
    return {
        "user_id": user["user_id"],
        "balance": user["balance"],
        "completed_count": done,
    }


@app.get("/admin/completions")
def admin_completions(task_id: int = 1, x_user_id: Optional[str] = Header(default=None)):
    if resolve_user(x_user_id) not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    with db() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) AS n FROM user_tasks WHERE task_id = ? AND status = 'done'",
            (task_id,),
        ).fetchone()["n"]
    return {"task_id": task_id, "count": cnt}


@app.post("/admin/set-balance")
def admin_set_balance(body: SetBalReq, x_user_id: Optional[str] = Header(default=None)):
    admin_id = resolve_user(x_user_id)
    if admin_id not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    nxt = max(0, int(body.balance))
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (body.user_id,))
        cur = conn.execute(
            "SELECT balance FROM users WHERE user_id = ?", (body.user_id,)
        ).fetchone()["balance"]
        conn.execute("UPDATE users SET balance = ? WHERE user_id = ?", (nxt, body.user_id))
        conn.execute(
            "INSERT INTO audit_log (admin_id, user_id, delta, balance_after, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                admin_id,
                body.user_id,
                nxt - cur,
                nxt,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    return {"user_id": body.user_id, "balance": nxt}
