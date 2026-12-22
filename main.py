from contextlib import asynccontextmanager, contextmanager
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from urllib.parse import parse_qsl
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
import httpx
from pydantic import BaseModel

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"].strip()
ADMIN_USER_ID = os.environ.get("ADMIN_USER_ID", "").strip()
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "tretyi23").strip().lstrip("@").lower()
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
AUTO_SET_WEBHOOK = os.environ.get("AUTO_SET_WEBHOOK", "1").strip().lower() in {"1", "true", "yes"}
WINTER_THEME = os.environ.get("WINTER_THEME", "").strip().lower() in {"1", "true", "yes"}
REF_SHARE_RATE = float(os.environ.get("REF_SHARE_RATE", "0.15"))

ALLOWED_WITHDRAW_TIERS = {15, 25, 50, 100}
NFT_MIN_BALANCE = 500
MAX_INIT_DATA_AGE_SEC = 86400
TASK_HOLD_SECONDS = 48 * 3600
ONLINE_WINDOW_SEC = 300
DB_PATH = os.environ.get("DB_PATH", "krono_stars.db")
BACKUP_SECRET = os.environ.get("BACKUP_SECRET", "").strip()
STATE_LOCK = threading.Lock()

TASKS = [
    {
        "id": 1,
        "title": "Подписка на Krono Stars",
        "icon": "★",
        "kind": "subscribe",
        "chat_id": "@krono_stars_channel",
        "reward": 0,
    },
]

RULES_TEXT = (
    "Правила Krono Stars\n\n"
    "1. Канал @krono_stars_channel — без начисления.\n"
    "2. Рефералка — 15% (холд 48ч).\n"
    "3. За накрутку — страйки.\n"
    "4. Вывод: 15, 25, 50, 100 ★.\n"
    "5. Поддержка: @Krono_Stars_support"
)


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


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _table_columns(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _ensure_column(conn, table, column, ddl_tail):
    if column not in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_tail}")


def _dedupe_user_tasks(conn):
    rows = conn.execute(
        "SELECT user_id, task_id, MIN(rowid) AS keep_rowid FROM user_tasks GROUP BY user_id, task_id HAVING COUNT(*) > 1"
    ).fetchall()
    for row in rows:
        conn.execute(
            "DELETE FROM user_tasks WHERE user_id = ? AND task_id = ? AND rowid != ?",
            (row["user_id"], row["task_id"], row["keep_rowid"]),
        )


def init_db():
    with get_db() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "user_id TEXT PRIMARY KEY, username TEXT NOT NULL DEFAULT '', "
            "referrer_id TEXT NOT NULL DEFAULT '', balance INTEGER NOT NULL DEFAULT 0, "
            "hold INTEGER NOT NULL DEFAULT 0, pending_rewards_json TEXT NOT NULL DEFAULT '[]', "
            "last_task_at REAL NOT NULL DEFAULT 0, last_seen_at REAL NOT NULL DEFAULT 0)"
        )
        for col, ddl in [
            ("referrer_id", "TEXT NOT NULL DEFAULT ''"),
            ("balance", "INTEGER NOT NULL DEFAULT 0"),
            ("hold", "INTEGER NOT NULL DEFAULT 0"),
            ("pending_rewards_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("last_task_at", "REAL NOT NULL DEFAULT 0"),
            ("last_seen_at", "REAL NOT NULL DEFAULT 0"),
        ]:
            _ensure_column(conn, "users", col, ddl)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS withdrawals ("
            "id TEXT PRIMARY KEY, user_id TEXT NOT NULL, username TEXT NOT NULL DEFAULT '', "
            "amount INTEGER NOT NULL, mode TEXT NOT NULL DEFAULT 'tier', "
            "status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS user_tasks ("
            "user_id TEXT NOT NULL, task_id INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'todo', time_label TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS idempotency ("
            "idem_key TEXT PRIMARY KEY, request_id TEXT NOT NULL, "
            "balance_after INTEGER NOT NULL DEFAULT 0, hold_after INTEGER NOT NULL DEFAULT 0, "
            "release_at REAL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS user_task_meta ("
            "user_id TEXT NOT NULL, task_id INTEGER NOT NULL, "
            "started_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (user_id, task_id))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS referral_rewards ("
            "referrer_id TEXT NOT NULL, referred_id TEXT NOT NULL, "
            "bonus INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'hold', "
            "created_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (referrer_id, referred_id))"
        )
        _dedupe_user_tasks(conn)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_user_tasks_unique ON user_tasks(user_id, task_id)")


def normalize_username(value):
    return (value or "").strip().lstrip("@").lower()


def format_leader_name(username, user_id):
    uname = normalize_username(username)
    if uname and not uname.isdigit():
        return f"@{uname}"
    tail = (user_id or "").strip()[-4:]
    return f"user_{tail}" if tail else "игрок"


def is_admin_user(tg_user):
    uid = str(tg_user.get("id") or "").strip()
    uname = normalize_username(tg_user.get("username"))
    allowed_ids = {x for x in (ADMIN_USER_ID, ADMIN_CHAT_ID) if x.lstrip("-").isdigit()}
    return (allowed_ids and uid in allowed_ids) or bool(ADMIN_USERNAME and uname == ADMIN_USERNAME)


def verify_init_data(init_data):
    if not init_data:
        raise HTTPException(401, "Missing init_data")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Missing hash")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(
        hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest(),
        received_hash,
    ):
        raise HTTPException(403, "Invalid init_data signature")
    if time.time() - int(pairs.get("auth_date", "0") or "0") > MAX_INIT_DATA_AGE_SEC:
        raise HTTPException(401, "Expired init_data")
    user_raw = pairs.get("user")
    if not user_raw:
        raise HTTPException(401, "Missing user in init_data")
    return json.loads(user_raw)


def require_tretyi23(init_data):
    user = verify_init_data(init_data)
    if not is_admin_user(user):
        raise HTTPException(403, "Доступ только для администратора")
    return user


def send_telegram(method, payload):
    try:
        r = httpx.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=payload, timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        print("Telegram API error:", exc)
        return None


def backup_sqlite_to_telegram(caption="Krono Stars авто-бэкап"):
    if not os.path.exists(DB_PATH):
        return False
    tmp_dir = tempfile.mkdtemp(prefix="krono_bak_")
    bak_path = os.path.join(tmp_dir, "krono_stars_backup.db")
    try:
        with STATE_LOCK:
            src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(bak_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        with open(bak_path, "rb") as f:
            r = httpx.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                data={"chat_id": ADMIN_CHAT_ID, "caption": caption},
                files={"document": ("krono_stars_backup.db", f, "application/octet-stream")},
                timeout=30,
            )
            r.raise_for_status()
        return True
    except Exception as exc:
        print("DB backup error:", exc)
        return False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def register_webhook_on_startup():
    if not AUTO_SET_WEBHOOK or not WEBHOOK_URL:
        return
    payload = {"url": WEBHOOK_URL}
    if WEBHOOK_SECRET:
        payload["secret_token"] = WEBHOOK_SECRET
    print("setWebhook result:", send_telegram("setWebhook", payload))


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    register_webhook_on_startup()
    yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def is_channel_member(chat_id, user_id):
    data = send_telegram("getChatMember", {"chat_id": chat_id, "user_id": user_id})
    return bool(
        data
        and data.get("ok")
        and (data.get("result") or {}).get("status") in {"member", "administrator", "creator"}
    )


def load_user_locked(conn, uid, uname=""):
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO users (user_id, username, referrer_id, balance, hold, pending_rewards_json, last_task_at, last_seen_at) "
            "VALUES (?, ?, '', 0, 0, '[]', 0, ?)",
            (uid, uname, time.time()),
        )
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
    username = uname or row["username"] or ""
    if uname and uname != row["username"]:
        conn.execute("UPDATE users SET username = ? WHERE user_id = ?", (uname, uid))
    return {
        "user_id": uid,
        "username": username,
        "referrer_id": row["referrer_id"] or "",
        "balance": int(row["balance"] or 0),
        "hold": int(row["hold"] or 0),
        "pending_rewards": json.loads(row["pending_rewards_json"] or "[]"),
        "last_task_at": float(row["last_task_at"] or 0),
        "last_seen_at": float(row["last_seen_at"] or 0),
    }


def save_user_locked(conn, u):
    conn.execute(
        "UPDATE users SET username = ?, referrer_id = ?, balance = ?, hold = ?, "
        "pending_rewards_json = ?, last_task_at = ?, last_seen_at = ? WHERE user_id = ?",
        (
            u.get("username", ""),
            u.get("referrer_id", ""),
            int(u.get("balance", 0)),
            int(u.get("hold", 0)),
            json.dumps(u.get("pending_rewards", []), ensure_ascii=False),
            float(u.get("last_task_at", 0)),
            float(u.get("last_seen_at", 0)),
            u["user_id"],
        ),
    )


def release_matured_rewards(u, now=None):
    now = time.time() if now is None else now
    still_locked, released = [], 0
    for e in u.get("pending_rewards") or []:
        amt, rel = int(e.get("amount", 0)), float(e.get("release_at", 0))
        if amt <= 0:
            continue
        if rel <= now:
            released += amt
        else:
            still_locked.append({"amount": amt, "release_at": rel})
    if released > 0:
        u["pending_rewards"] = still_locked
        u["hold"] = max(0, int(u.get("hold", 0)) - released)
        u["balance"] = int(u.get("balance", 0)) + released
    return released


def next_reward_release_at(u):
    p = u.get("pending_rewards") or []
    return min((float(x.get("release_at", 0)) for x in p if int(x.get("amount", 0)) > 0), default=None)


def grant_referral_share_locked(conn, referred_user, earned_reward, now):
    ref_id, uid = (referred_user.get("referrer_id") or "").strip(), referred_user["user_id"]
    if not ref_id or ref_id == uid or earned_reward <= 0 or REF_SHARE_RATE <= 0:
        return None, 0
    share = max(1, int(earned_reward * REF_SHARE_RATE))
    ref_u = load_user_locked(conn, ref_id)
    release_matured_rewards(ref_u, now)
    ref_u["hold"] += share
    ref_u["pending_rewards"].append({"amount": share, "release_at": now + TASK_HOLD_SECONDS})
    save_user_locked(conn, ref_u)
    conn.execute(
        "INSERT INTO referral_rewards (referrer_id, referred_id, bonus, status, created_at) VALUES (?, ?, ?, 'hold', ?) "
        "ON CONFLICT(referrer_id, referred_id) DO UPDATE SET bonus = referral_rewards.bonus + excluded.bonus, "
        "status = 'hold', created_at = excluded.created_at",
        (ref_id, uid, share, now),
    )
    return ref_id, share


def build_referrals_summary(conn, uid):
    rows = conn.execute(
        "SELECT u.user_id, u.username, COALESCE(rr.bonus, 0) AS bonus, COALESCE(rr.status, 'active') AS status "
        "FROM users u LEFT JOIN referral_rewards rr ON rr.referrer_id = u.referrer_id AND rr.referred_id = u.user_id "
        "WHERE u.referrer_id = ?",
        (uid,),
    ).fetchall()
    items = [
        {"user_id": r["user_id"], "username": r["username"] or r["user_id"], "bonus": int(r["bonus"]), "status": r["status"]}
        for r in rows
    ]
    return items, len(items), sum(x["bonus"] for x in items)


def build_user_tasks(conn, uid):
    pm = {
        r["task_id"]: {"status": r["status"], "time": r["time_label"]}
        for r in conn.execute("SELECT task_id, status, time_label FROM user_tasks WHERE user_id = ?", (uid,)).fetchall()
    }
    return [{**t, "status": pm.get(t["id"], {}).get("status", "todo"), "time": pm.get(t["id"], {}).get("time", "")} for t in TASKS]


def build_leaders_payload(conn, now):
    week_cut, all_r, week_r = now - 7 * 86400, [], []
    for r in conn.execute("SELECT * FROM users").fetchall():
        u = {
            "user_id": r["user_id"],
            "username": r["username"],
            "balance": int(r["balance"] or 0),
            "hold": int(r["hold"] or 0),
            "pending_rewards": json.loads(r["pending_rewards_json"] or "[]"),
            "last_task_at": float(r["last_task_at"] or 0),
            "last_seen_at": float(r["last_seen_at"] or 0),
        }
        if release_matured_rewards(u, now) > 0:
            save_user_locked(conn, u)
        stars = u["balance"] + u["hold"]
        if stars > 0:
            item = {"name": format_leader_name(u["username"], u["user_id"]), "stars": stars}
            all_r.append(item)
            if u["last_task_at"] >= week_cut:
                week_r.append(item)
    for arr in (all_r, week_r):
        arr.sort(key=lambda x: x["stars"], reverse=True)
        for i, item in enumerate(arr[:20], start=1):
            item["rank"] = i
    return {"all": all_r[:20], "week": week_r[:20]}


def decide_withdrawal_locked(conn, req_id, action):
    row = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (req_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Заявка не найдена")
    if row["status"] != "pending":
        raise HTTPException(409, "Заявка уже обработана")
    u, amt = load_user_locked(conn, row["user_id"], row["username"] or ""), int(row["amount"])
    if action == "approve":
        u["hold"], status, msg = max(0, u["hold"] - amt), "approved", f"Заявка #{req_id} на {amt} ★ одобрена."
    elif action == "reject":
        u["hold"], u["balance"], status, msg = max(0, u["hold"] - amt), u["balance"] + amt, "rejected", f"Заявка #{req_id} на {amt} ★ отклонена, звёзды возвращены."
    else:
        raise HTTPException(400, "Неизвестное действие")
    save_user_locked(conn, u)
    conn.execute("UPDATE withdrawals SET status = ? WHERE id = ?", (status, req_id))
    return status, msg, row["user_id"]


@app.get("/")
def root_health():
    return {"ok": True, "service": "krono-stars-api"}


@app.get("/leaders")
def leaders(period="all"):
    with STATE_LOCK, get_db() as conn:
        payload = build_leaders_payload(conn, time.time())
    return {"rows": payload["week" if period == "week" else "all"]}


@app.post("/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET and not hmac.compare_digest(
        request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), WEBHOOK_SECRET
    ):
        raise HTTPException(403, "Invalid webhook secret")
    update = await request.json()
    if not isinstance(update, dict):
        raise HTTPException(400, "Invalid update payload")
    cb = update.get("callback_query")
    if cb:
        cb_id, from_u, data = str(cb.get("id") or ""), cb.get("from") or {}, str(cb.get("data") or "")
        msg_o = cb.get("message") or {}
        cid, mid, orig = (msg_o.get("chat") or {}).get("id"), msg_o.get("message_id"), msg_o.get("text") or ""
        if data == "rules":
            if cid is not None:
                send_telegram("sendMessage", {"chat_id": cid, "text": RULES_TEXT})
            send_telegram("answerCallbackQuery", {"callback_query_id": cb_id})
            return {"ok": True}
        if data.startswith("wd:") and len(data.split(":")) == 3:
            _, act, req_id = data.split(":")
            if not is_admin_user(from_u):
                send_telegram("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Нет прав администратора"})
                return {"ok": True}
            try:
                with STATE_LOCK, get_db() as conn:
                    st, umsg, tuid = decide_withdrawal_locked(conn, req_id, act)
                send_telegram("sendMessage", {"chat_id": tuid, "text": umsg})
                if cid is not None and mid is not None:
                    send_telegram(
                        "editMessageText",
                        {
                            "chat_id": cid,
                            "message_id": mid,
                            "text": f"{orig}\n\n[{'ОДОБРЕНО' if st == 'approved' else 'ОТКЛОНЕНО'}]",
                        },
                    )
                send_telegram("answerCallbackQuery", {"callback_query_id": cb_id, "text": umsg})
            except HTTPException as exc:
                send_telegram("answerCallbackQuery", {"callback_query_id": cb_id, "text": str(exc.detail), "show_alert": True})
            return {"ok": True}
        send_telegram("answerCallbackQuery", {"callback_query_id": cb_id})
        return {"ok": True}
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return {"ok": True}
    text, cid = (msg.get("text") or "").strip(), (msg.get("chat") or {}).get("id")
    fu = msg.get("from") or {}
    uid, uname, now = str(fu.get("id") or ""), normalize_username(fu.get("username")), time.time()
    if uid and cid is not None and text.startswith("/start"):
        arg = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        ref = arg[4:].strip() if arg.startswith("ref_") and arg[4:].strip().isdigit() else ""
        with STATE_LOCK, get_db() as conn:
            u = load_user_locked(conn, uid, uname)
            if ref and ref != uid and not u.get("referrer_id"):
                u["referrer_id"] = ref
            u["last_seen_at"] = now
            save_user_locked(conn, u)
        rows = [[{"text": "Открыть Krono Stars", "web_app": {"url": WEBAPP_URL}}]] if WEBAPP_URL else []
        rows.append(
            [
                {"text": "Канал ★", "url": "https://t.me/krono_stars_channel"},
                {"text": "Поддержка ★", "url": "https://t.me/Krono_Stars_support"},
                {"text": "Правила", "callback_data": "rules"},
            ]
        )
        send_telegram(
            "sendMessage",
            {
                "chat_id": cid,
                         "text": f"Krono Stars{' • Winter Edition' if WINTER_THEME else ''}\n\nРефералка: {int(round(REF_SHARE_RATE * 100))}% с дохода друзей.",
                "reply_markup": {"inline_keyboard": rows},
            },
        )
    return {"ok": True}


@app.get("/bootstrap")
def bootstrap(init_data="", user_id="", username=""):
    tg_u = verify_init_data(init_data)
    uid, uname, now = str(tg_u["id"]), normalize_username(tg_u.get("username") or username), time.time()
    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        release_matured_rewards(u, now)
        u["last_seen_at"] = now
        save_user_locked(conn, u)
        wds = [
            dict(r)
            for r in conn.execute(
                "SELECT id, user_id, username, amount, mode, status FROM withdrawals WHERE user_id = ?", (uid,)
            ).fetchall()
        ]
        tasks = build_user_tasks(conn, uid)
        refs, refs_cnt, refs_bon = build_referrals_summary(conn, uid)
        leaders_p = build_leaders_payload(conn, now)
        bal, hold, rel = u["balance"], u["hold"], next_reward_release_at(u)
    return {
        "theme": "winter" if WINTER_THEME else "default",
        "balance": bal,
        "hold": hold,
        "hold_release_at": rel,
        "last_task_at": u.get("last_task_at", 0),
        "task_hold_hours": 48,
        "is_admin": is_admin_user(tg_u),
        "tasks": tasks,
        "referrals": refs,
        "referrals_count": refs_cnt,
        "referrals_bonus": refs_bon,
        "withdrawals": list(reversed(wds)),
        "leaders": leaders_p,
    }


@app.post("/tasks/check")
def check_task(req: TaskCheckReq):
    tg_u = verify_init_data(req.init_data)
    uid, uname, now = str(tg_u["id"]), normalize_username(tg_u.get("username")), time.time()
    task = next((t for t in TASKS if t["id"] == req.task_id), None)
    if not task:
        raise HTTPException(404, "Задание не найдено")
    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        release_matured_rewards(u, now)
        u["last_seen_at"] = now
        save_user_locked(conn, u)
        ex = conn.execute(
            "SELECT status, time_label FROM user_tasks WHERE user_id = ? AND task_id = ?", (uid, req.task_id)
        ).fetchone()
        if ex:
            return {
                "status": ex["status"],
                "time": ex["time_label"],
                "already_completed": True,
                "message": "Задание уже выполнено или проверяется",
                "balance": u["balance"],
                "hold": u["hold"],
                "hold_release_at": next_reward_release_at(u),
            }
        if task.get("kind") in {"subscribe", "subscribe_react"} and not is_channel_member(task["chat_id"], int(tg_u["id"])):
            return {"status": "todo", "time": "нет подписки", "message": "Сначала подпишись на канал"}
        reward = int(task.get("reward", 0))
        st_val, t_lbl = ("hold", "48ч") if reward > 0 else ("done", "готово")
        if reward > 0:
            u["hold"] += reward
            u["pending_rewards"].append({"amount": reward, "release_at": now + TASK_HOLD_SECONDS})
        u["last_task_at"] = now
        cur = conn.execute(
            "INSERT OR IGNORE INTO user_tasks (user_id, task_id, status, time_label) VALUES (?, ?, ?, ?)",
            (uid, req.task_id, st_val, t_lbl),
        )
        if cur.rowcount == 0:
            return {
                "status": "done",
                "time": "готово",
                "already_completed": True,
                "balance": u["balance"],
                "hold": u["hold"],
                "hold_release_at": next_reward_release_at(u),
            }
        ref_n = grant_referral_share_locked(conn, u, reward, now) if reward > 0 else (None, 0)
        save_user_locked(conn, u)
        if ref_n[0] and ref_n[1] > 0:
            send_telegram("sendMessage", {"chat_id": ref_n[0], "text": f"Друг {'@' + uname if uname else uid} получил +{ref_n[1]} ★"})
    return {
        "status": st_val,
        "time": t_lbl,
        "message": f"+{reward} ★ отправлено в холд на 48ч" if reward > 0 else "Канал открыт",
        "balance": u["balance"],
        "hold": u["hold"],
        "hold_release_at": next_reward_release_at(u),
    }


@app.post("/withdraw")
def create_withdraw(req: WithdrawReq):
    tg_u = verify_init_data(req.init_data)
    uid, uname, now = str(tg_u["id"]), normalize_username(tg_u.get("username")), time.time()
    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        u["last_seen_at"] = now
        release_matured_rewards(u, now)
        is_nft = req.mode == "nft_all" or int(req.amount) >= NFT_MIN_BALANCE
        if is_nft:
            if u["balance"] < NFT_MIN_BALANCE:
                raise HTTPException(400, f"Для NFT нужно минимум {NFT_MIN_BALANCE} ★")
            amt = int(u["balance"])
        else:
            if req.amount not in ALLOWED_WITHDRAW_TIERS:
                raise HTTPException(400, "Недопустимый пакет")
            if u["balance"] < req.amount:
                raise HTTPException(400, "Недостаточно звёзд")
            amt = int(req.amount)
        u["balance"] -= amt
        u["hold"] += amt
        save_user_locked(conn, u)
        req_id = uuid.uuid4().hex[:8]
        item = {"id": req_id, "user_id": uid, "username": uname, "amount": amt, "mode": "nft_all" if is_nft else "tier", "status": "pending"}
        conn.execute(
            "INSERT INTO withdrawals (id, user_id, username, amount, mode, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (req_id, uid, uname, amt, item["mode"], "pending", now),
        )
        send_telegram(
            "sendMessage",
            {"chat_id": ADMIN_CHAT_ID, "text": f"Заявка на вывод #{req_id}\nПользователь: {'@' + uname if uname else uid}\nСумма: {amt} ★"},
        )
    return {"ok": True, "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "request": item}


@app.post("/admin/set-balance")
def admin_set_balance(req: SetBalanceReq):
    require_tretyi23(req.init_data)
    if req.balance < 0:
        raise HTTPException(400, "Баланс не может быть отрицательным")
    key = normalize_username(req.target)
    with STATE_LOCK, get_db() as conn:
        row = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ? OR lower(username) = ?", (req.target.strip(), key)
        ).fetchone()
        uid = row["user_id"] if row else req.target.strip()
        u = load_user_locked(conn, uid, key)
        u["balance"] = int(req.balance)
        save_user_locked(conn, u)
    return {"ok": True, "user_id": uid, "balance": int(req.balance), "message": f"Баланс установлен: {int(req.balance)} ★"}


@app.get("/admin/withdrawals")
def list_admin_withdrawals(init_data=""):
    require_tretyi23(init_data)
    with STATE_LOCK, get_db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT id, user_id, username, amount, mode, status FROM withdrawals ORDER BY rowid DESC").fetchall()]
    return {"items": rows}


@app.post("/admin/withdrawals/{req_id}/decide")
def decide_withdrawal(req_id: str, req: DecideReq):
    require_tretyi23(req.init_data)
    with STATE_LOCK, get_db() as conn:
        st, msg, uid = decide_withdrawal_locked(conn, req_id, req.action)
    send_telegram("sendMessage", {"chat_id": uid, "text": msg})
    return {"ok": True, "status": st, "message": msg}


@app.get("/admin/stats")
def admin_stats(init_data=""):
    require_tretyi23(init_data)
    now = time.time()
    with STATE_LOCK, get_db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        online = (
            conn.execute("SELECT COUNT(*) FROM users WHERE last_seen_at >= ?", (now - ONLINE_WINDOW_SEC,)).fetchone()[0]
            if "last_seen_at" in _table_columns(conn, "users")
            else 0
        )
        titles = {t["id"]: t["title"] for t in TASKS}
        rows = conn.execute(
            "SELECT task_id, COUNT(DISTINCT user_id) AS attempts, "
            "COUNT(DISTINCT CASE WHEN status = 'done' THEN user_id END) AS done_cnt "
            "FROM user_tasks GROUP BY task_id ORDER BY task_id"
        ).fetchall()
        tasks = [
            {
                "task_id": r["task_id"],
                "title": titles.get(r["task_id"], f"Task #{r['task_id']}"),
                "completed_users": r["done_cnt"],
                "total_attempts": r["attempts"],
            }
            for r in rows
        ]
    return {"online_5m": online, "total_users": total, "window_sec": ONLINE_WINDOW_SEC, "tasks": tasks}


@app.get("/admin/users/{target}/profile")
def admin_user_profile(target: str, init_data=""):
    require_tretyi23(init_data)
    key = normalize_username(target)
    with STATE_LOCK, get_db() as conn:
        u = conn.execute("SELECT * FROM users WHERE user_id = ? OR lower(username) = ?", (target.strip(), key)).fetchone()
        if not u:
            raise HTTPException(404, "Пользователь не найден")
        uid = u["user_id"]
        done_cnt = conn.execute("SELECT COUNT(*) FROM user_tasks WHERE user_id = ? AND status = 'done'", (uid,)).fetchone()[0]
        refs = conn.execute("SELECT COUNT(*) FROM users WHERE referrer_id = ?", (uid,)).fetchone()[0]
        wd = dict(
            conn.execute(
                "SELECT COUNT(*) AS total_count, "
                "COALESCE(SUM(CASE WHEN status='approved' THEN amount ELSE 0 END), 0) AS approved_sum, "
                "COALESCE(SUM(CASE WHEN status='pending' THEN amount ELSE 0 END), 0) AS pending_sum "
                "FROM withdrawals WHERE user_id = ?",
                (uid,),
            ).fetchone()
        )
    return {
        "user_id": uid,
        "username": u["username"],
        "referrer_id": u["referrer_id"],
        "balance": int(u["balance"] or 0),
        "hold": int(u["hold"] or 0),
        "last_seen_at": float(u["last_seen_at"] or 0),
        "tasks_done": done_cnt,
        "referrals_count": refs,
        "withdrawals": wd,
    }


@app.get("/admin/tasks/{task_id}/completions")
def admin_task_completions(task_id: int, init_data=""):
    require_tretyi23(init_data)
    with STATE_LOCK, get_db() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT ut.user_id, u.username, ut.status, ut.time_label "
                "FROM user_tasks ut LEFT JOIN users u ON u.user_id = ut.user_id "
                "WHERE ut.task_id = ? ORDER BY ut.rowid DESC",
                (task_id,),
            ).fetchall()
        ]
    return {"task_id": task_id, "completed_users": sum(1 for r in rows if r["status"] == "done"), "users": rows}


@app.post("/admin/backup")
def trigger_backup(request: Request):
    if not BACKUP_SECRET or not hmac.compare_digest(request.headers.get("X-Backup-Secret", ""), BACKUP_SECRET):
        raise HTTPException(403, "Forbidden")
    if not backup_sqlite_to_telegram():
        raise HTTPException(500, "Backup failed")
    return {"ok": True}
 
