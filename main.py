import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"].strip()
ADMIN_USER_ID = os.environ.get("ADMIN_USER_ID", "").strip()
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "tretyi23").strip().lstrip("@").lower()
ALLOWED_WITHDRAW_TIERS = {15, 25, 50, 100}
NFT_MIN_BALANCE = 500
MAX_INIT_DATA_AGE_SEC = 86400
TASK_HOLD_SECONDS = 48 * 3600
DB_PATH = os.environ.get("DB_PATH", "krono_stars.db")

STATE_LOCK = threading.Lock()

# Сюда добавляются задания по каналам:
# kind: "subscribe" | "subscribe_react"
TASKS = [
    {
        "id": 1,
        "title": "Подписка на Krono Stars",
        "icon": "★",
        "kind": "subscribe",
        "chat_id": "@krono_stars_channel",
        "url": "https://t.me/krono_stars_channel",
        "reward": 0,
        "meta": "Канал проекта",
        "time": "без награды",
    },
]


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                balance INTEGER NOT NULL DEFAULT 0,
                hold INTEGER NOT NULL DEFAULT 0,
                pending_rewards_json TEXT NOT NULL DEFAULT '[]',
                last_task_at REAL NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                amount INTEGER NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency (
                idem_key TEXT PRIMARY KEY,
                request_id TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_tasks (
                user_id TEXT NOT NULL,
                task_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                time_label TEXT NOT NULL,
                PRIMARY KEY (user_id, task_id)
            )
        """)


init_db()


def normalize_username(value: str | None) -> str:
    return (value or "").strip().lstrip("@").lower()


def is_admin_user(tg_user: dict) -> bool:
    uid = str(tg_user.get("id") or "").strip()
    uname = normalize_username(tg_user.get("username"))

    allowed_ids = {x for x in (ADMIN_USER_ID, ADMIN_CHAT_ID) if x.lstrip("-").isdigit()}
    if allowed_ids and uid in allowed_ids:
        return True
    return bool(ADMIN_USERNAME and uname == ADMIN_USERNAME)


def verify_init_data(init_data: str) -> dict:
    if not init_data:
        raise HTTPException(401, "Missing init_data")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Missing hash")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(403, "Invalid init_data signature")

    auth_date = int(pairs.get("auth_date", "0") or "0")
    if time.time() - auth_date > MAX_INIT_DATA_AGE_SEC:
        raise HTTPException(401, "Expired init_data")

    user_raw = pairs.get("user")
    if not user_raw:
        raise HTTPException(401, "Missing user in init_data")
    return json.loads(user_raw)


def require_tretyi23(init_data: str) -> dict:
    user = verify_init_data(init_data)
    if not is_admin_user(user):
        raise HTTPException(403, "Доступ только для администратора")
    return user


def send_telegram(method: str, payload: dict) -> dict | None:
    try:
        r = httpx.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        print("Telegram API error:", exc)
        return None


def is_channel_member(chat_id: str, user_id: int) -> bool:
    data = send_telegram("getChatMember", {"chat_id": chat_id, "user_id": user_id})
    if not data or not data.get("ok"):
        return False
    status = (data.get("result") or {}).get("status")
    return status in {"member", "administrator", "creator"}


def load_user_locked(conn: sqlite3.Connection, uid: str, uname: str = "") -> dict:
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO users (user_id, username, balance, hold, pending_rewards_json, last_task_at) VALUES (?, ?, 0, 0, '[]', 0)",
            (uid, uname),
        )
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()

    pending = json.loads(row["pending_rewards_json"] or "[]")
    username = uname or row["username"] or ""
    if uname and uname != row["username"]:
        conn.execute("UPDATE users SET username = ? WHERE user_id = ?", (uname, uid))

    return {
        "user_id": uid,
        "username": username,
        "balance": int(row["balance"]),
        "hold": int(row["hold"]),
        "pending_rewards": pending,
        "last_task_at": float(row["last_task_at"] or 0),
    }


def save_user_locked(conn: sqlite3.Connection, u: dict) -> None:
    conn.execute(
        """
        UPDATE users
        SET username = ?, balance = ?, hold = ?, pending_rewards_json = ?, last_task_at = ?
        WHERE user_id = ?
        """,
        (
            u.get("username", ""),
            int(u.get("balance", 0)),
            int(u.get("hold", 0)),
            json.dumps(u.get("pending_rewards") or []),
            float(u.get("last_task_at", 0)),
            u["user_id"],
        ),
    )


def release_matured_rewards(u: dict, now: float | None = None) -> int:
    now = time.time() if now is None else now
    pending = u.get("pending_rewards") or []
    still_locked = []
    released_total = 0

    for entry in pending:
        amt = int(entry.get("amount", 0))
        release_at = float(entry.get("release_at", 0))
        if amt <= 0:
            continue
        if release_at <= now:
            released_total += amt
        else:
            still_locked.append({"amount": amt, "release_at": release_at})

    if released_total > 0:
        u["pending_rewards"] = still_locked
        u["hold"] = max(0, int(u.get("hold", 0)) - released_total)
        u["balance"] = int(u.get("balance", 0)) + released_total

    return released_total


def next_reward_release_at(u: dict) -> float | None:
    pending = u.get("pending_rewards") or []
    if not pending:
        return None
    return min(float(x.get("release_at", 0)) for x in pending if int(x.get("amount", 0)) > 0)


def build_user_tasks(conn: sqlite3.Connection, uid: str) -> list[dict]:
    rows = conn.execute(
        "SELECT task_id, status, time_label FROM user_tasks WHERE user_id = ?",
        (uid,),
    ).fetchall()
    progress_map = {int(r["task_id"]): {"status": r["status"], "time": r["time_label"]} for r in rows}

    result = []
    for t in TASKS:
        progress = progress_map.get(t["id"], {})
        result.append({
            **t,
            "status": progress.get("status", "todo"),
            "time": progress.get("time", t["time"]),
        })
    return result


class WithdrawReq(BaseModel):
    amount: int
    init_data: str
    idempotency_key: str | None = None
    mode: str | None = None


class SetBalanceReq(BaseModel):
    target: str
    balance: int
    init_data: str


class DecideReq(BaseModel):
    action: str
    init_data: str


class TaskCheckReq(BaseModel):
    task_id: int
    init_data: str = ""
    user_id: str | None = None


@app.get("/bootstrap")
def bootstrap(init_data: str = "", user_id: str = "", username: str = ""):
    tg_user = verify_init_data(init_data)
    uid = str(tg_user["id"])
    uname = normalize_username(tg_user.get("username"))
    now = time.time()

    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        if release_matured_rewards(u, now) > 0:
            save_user_locked(conn, u)
        wd_rows = conn.execute(
            "SELECT id, user_id, username, amount, mode, status FROM withdrawals WHERE user_id = ?",
            (uid,),
        ).fetchall()
        user_items = [dict(r) for r in wd_rows]
        balance = u["balance"]
        hold = u["hold"]
        release_at = next_reward_release_at(u)
        last_task_at = u.get("last_task_at", 0)
        tasks = build_user_tasks(conn, uid)

    return {
        "balance": balance,
        "hold": hold,
        "hold_release_at": release_at,
        "last_task_at": last_task_at,
        "task_hold_hours": 48,
        "is_admin": is_admin_user(tg_user),
        "tasks": tasks,
        "withdrawals": list(reversed(user_items)),
        "leaders": {"all": [], "week": []},
    }


@app.get("/leaders")
def leaders(period: str = "all"):
    now = time.time()
    rows = []
    with STATE_LOCK, get_db() as conn:
        user_rows = conn.execute("SELECT * FROM users").fetchall()
        for r in user_rows:
            u = {
                "user_id": r["user_id"],
                "username": r["username"],
                "balance": int(r["balance"]),
                "hold": int(r["hold"]),
                "pending_rewards": json.loads(r["pending_rewards_json"] or "[]"),
                "last_task_at": float(r["last_task_at"] or 0),
            }
            if release_matured_rewards(u, now) > 0:
                save_user_locked(conn, u)
            stars = int(u["balance"]) + int(u["hold"])
            if stars > 0:
                rows.append({"name": u.get("username") or u["user_id"], "stars": stars})

    rows.sort(key=lambda x: x["stars"], reverse=True)
    for i, r in enumerate(rows[:20], start=1):
        r["rank"] = i
    return {"rows": rows[:20]}


@app.post("/tasks/check")
def check_task(req: TaskCheckReq):
    tg_user = verify_init_data(req.init_data)
    uid = str(tg_user["id"])
    uname = normalize_username(tg_user.get("username"))
    task = next((t for t in TASKS if t["id"] == req.task_id), None)
    if not task:
        raise HTTPException(404, "Задание не найдено")

    now = time.time()
    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        if release_matured_rewards(u, now) > 0:
            save_user_locked(conn, u)
        existing = conn.execute(
            "SELECT status, time_label FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (uid, task["id"]),
        ).fetchone()
        if existing and existing["status"] == "done":
            return {
                "status": "done",
                "time": "выполнено",
                "balance": u["balance"],
                "hold": u["hold"],
                "hold_release_at": next_reward_release_at(u),
                "message": "Уже засчитано",
            }

    subscribed = is_channel_member(task["chat_id"], int(tg_user["id"]))
    if not subscribed:
        return {"status": "todo", "time": "нет подписки", "message": "Сначала подпишись на канал"}

    reward = int(task.get("reward", 0))
    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        release_matured_rewards(u, now)
        existing = conn.execute(
            "SELECT status, time_label FROM user_tasks WHERE user_id = ? AND task_id = ?",
            (uid, task["id"]),
        ).fetchone()
        if existing and existing["status"] == "done":
            save_user_locked(conn, u)
            return {
                "status": "done",
                "time": "выполнено",
                "balance": u["balance"],
                "hold": u["hold"],
                "hold_release_at": next_reward_release_at(u),
                "message": "Уже засчитано",
            }

        u["last_task_at"] = now
        release_at = now + TASK_HOLD_SECONDS

        if reward > 0:
            u["hold"] += reward
            u["pending_rewards"].append({"amount": reward, "release_at": release_at})
        save_user_locked(conn, u)

        if task.get("kind") == "subscribe_react":
            status_val, time_label = "hold", "холд 48ч"
            msg = f"+{reward} ★ в холде на 48 часов" if reward > 0 else "Подписка есть, проверка реакций"
        else:
            status_val, time_label = "done", "готово"
            msg = f"+{reward} ★ отправлено в холд на 48ч" if reward > 0 else "Канал открыт"

        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status, time_label)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, task_id) DO UPDATE SET status = excluded.status, time_label = excluded.time_label
            """,
            (uid, task["id"], status_val, time_label),
        )

        return {
            "status": status_val,
            "time": time_label,
            "balance": u["balance"],
            "hold": u["hold"],
            "hold_release_at": next_reward_release_at(u),
            "message": msg,
        }


@app.post("/withdraw")
def create_withdraw(req: WithdrawReq):
    tg_user = verify_init_data(req.init_data)
    uid = str(tg_user["id"])
    uname = normalize_username(tg_user.get("username"))
    now = time.time()

    with STATE_LOCK, get_db() as conn:
        if req.idempotency_key:
            idem_row = conn.execute(
                "SELECT request_id FROM idempotency WHERE idem_key = ?",
                (req.idempotency_key,),
            ).fetchone()
            if idem_row:
                wd_row = conn.execute(
                    "SELECT id, user_id, username, amount, mode, status FROM withdrawals WHERE id = ?",
                    (idem_row["request_id"],),
                ).fetchone()
                u = load_user_locked(conn, uid, uname)
                if release_matured_rewards(u, now) > 0:
                    save_user_locked(conn, u)
                return {
                    "ok": True,
                    "balance": u["balance"],
                    "hold": u["hold"],
                    "hold_release_at": next_reward_release_at(u),
                    "request": dict(wd_row) if wd_row else None,
                }

        u = load_user_locked(conn, uid, uname)
        release_matured_rewards(u, now)

        is_nft_all = req.mode == "nft_all" or int(req.amount) >= NFT_MIN_BALANCE

        if is_nft_all:
            if u["balance"] < NFT_MIN_BALANCE:
                raise HTTPException(400, f"Для NFT нужно минимум {NFT_MIN_BALANCE} ★ на доступном балансе")
            withdraw_amount = int(u["balance"])
        else:
            if req.amount not in ALLOWED_WITHDRAW_TIERS:
                raise HTTPException(400, "Недопустимый пакет")
            if u["balance"] < req.amount:
                raise HTTPException(400, "Недостаточно звёзд на доступном балансе (часть может быть в холде 48ч)")
            withdraw_amount = int(req.amount)

        u["balance"] -= withdraw_amount
        u["hold"] += withdraw_amount
        save_user_locked(conn, u)

        req_id = uuid.uuid4().hex[:8]
        tier_note = " (NFT / ВЕСЬ БАЛАНС)" if is_nft_all else ""
        item = {
            "id": req_id,
            "user_id": uid,
            "username": uname,
            "amount": withdraw_amount,
            "mode": "nft_all" if is_nft_all else "tier",
            "status": "pending",
        }
        conn.execute(
            "INSERT INTO withdrawals (id, user_id, username, amount, mode, status) VALUES (?, ?, ?, ?, ?, ?)",
            (req_id, uid, uname, withdraw_amount, item["mode"], "pending"),
        )
        if req.idempotency_key:
            conn.execute(
                "INSERT OR IGNORE INTO idempotency (idem_key, request_id) VALUES (?, ?)",
                (req.idempotency_key, req_id),
            )

        balance_after = u["balance"]
        hold_after = u["hold"]
        release_at = next_reward_release_at(u)

    send_telegram("sendMessage", {
        "chat_id": ADMIN_CHAT_ID,
        "text": (
            f"Заявка на вывод #{req_id}{tier_note}\n"
            f"Пользователь: @{uname or uid}\n"
            f"Сумма к списанию: {withdraw_amount} ★"
        ),
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "Одобрить", "callback_data": f"wd:approve:{req_id}"},
                {"text": "Отклонить", "callback_data": f"wd:reject:{req_id}"},
            ]]
        },
    })
    return {
        "ok": True,
        "balance": balance_after,
        "hold": hold_after,
        "hold_release_at": release_at,
        "request": item,
    }


@app.post("/admin/set-balance")
def admin_set_balance(req: SetBalanceReq):
    require_tretyi23(req.init_data)
    if req.balance < 0:
        raise HTTPException(400, "Баланс не может быть отрицательным")

    target_key = normalize_username(req.target)
    with STATE_LOCK, get_db() as conn:
        found_uid = req.target.strip()
        row = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ? OR lower(username) = ?",
            (target_key, target_key),
        ).fetchone()
        if row:
            found_uid = row["user_id"]

        u = load_user_locked(conn, found_uid, target_key)
        u["balance"] = int(req.balance)
        save_user_locked(conn, u)
        balance_val = u["balance"]

    return {"ok": True, "user_id": found_uid, "balance": balance_val, "message": f"Баланс установлен: {balance_val} ★"}


@app.get("/admin/withdrawals")
def list_admin_withdrawals(init_data: str = ""):
    require_tretyi23(init_data)
    with STATE_LOCK, get_db() as conn:
        rows = conn.execute("SELECT id, user_id, username, amount, mode, status FROM withdrawals").fetchall()
        items = [dict(r) for r in rows]
    return {"items": items}


@app.post("/admin/withdrawals/{req_id}/decide")
def decide_withdraw(req_id: str, req: DecideReq):
    require_tretyi23(req.init_data)
    with STATE_LOCK, get_db() as conn:
        row = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (req_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Заявка не найдена")
        if row["status"] != "pending":
            raise HTTPException(409, "Заявка уже обработана")

        u = load_user_locked(conn, row["user_id"], row["username"] or "")
        amount = int(row["amount"])
        if req.action == "approve":
            u["hold"] = max(0, u["hold"] - amount)
            status = "approved"
            msg = f"Заявка #{req_id} на {amount} ★ одобрена."
        elif req.action == "reject":
            u["hold"] = max(0, u["hold"] - amount)
            u["balance"] += amount
            status = "rejected"
            msg = f"Заявка #{req_id} на {amount} ★ отклонена, звёзды возвращены."
        else:
            raise HTTPException(400, "Неизвестное действие")

        save_user_locked(conn, u)
        conn.execute("UPDATE withdrawals SET status = ? WHERE id = ?", (status, req_id))
        user_id = row["user_id"]

    send_telegram("sendMessage", {"chat_id": user_id, "text": msg})
    return {"ok": True, "status": status, "message": msg}
