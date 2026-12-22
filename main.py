import hashlib, hmac, json, os, shutil, sqlite3, tempfile, threading, time, uuid
from contextlib import asynccontextmanager, contextmanager
from urllib.parse import parse_qsl
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"].strip()
ADMIN_USER_ID = os.environ.get("ADMIN_USER_ID", "").strip()
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "tretyi23").strip().lstrip("@").lower()
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
AUTO_SET_WEBHOOK = os.environ.get("AUTO_SET_WEBHOOK", "1").strip().lower() in {"1", "true", "yes"}
WINTER_THEME = os.environ.get("WINTER_THEME", "").strip().lower() in {"1", "true", "yes", "on"}
REF_SHARE_RATE = float(os.environ.get("REF_SHARE_RATE", "0.15"))

ALLOWED_WITHDRAW_TIERS = {15, 25, 50, 100}
NFT_MIN_BALANCE = 500
MAX_INIT_DATA_AGE_SEC = 86400
TASK_HOLD_SECONDS = 48 * 3600
DB_PATH = os.environ.get("DB_PATH", "krono_stars.db")
BACKUP_SECRET = os.environ.get("BACKUP_SECRET", "").strip()
STATE_LOCK = threading.Lock()

TASKS = [
    {"id": 1, "title": "Подписка на Krono Stars", "icon": "★", "kind": "subscribe", "chat_id": "@krono_stars_channel", "url": "https://t.me/krono_stars_channel", "reward": 0, "meta": "Канал проекта", "time": "без награды"},
]
RULES_TEXT = (
    "Правила Krono Stars\n\n"
    "1. Переход в канал @krono_stars_channel — информационный, звёзды за него не начисляются.\n"
    "2. Реферальный бонус — 15% от дохода приглашённого друга (в холд 48ч, антифрод).\n"
    "3. За накрутку, мультиаккаунты и обход проверок начисляются страйки (лимит — 3/3).\n"
    "4. Доступные пакеты вывода подарками: 15, 25, 50 и 100 ★ (при отсутствии нарушений).\n"
    "5. По спорным ситуациям: @Krono_Stars_support"
)

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db() -> None:
    with get_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS users (user_id TEXT PRIMARY KEY, username TEXT NOT NULL DEFAULT '', referrer_id TEXT NOT NULL DEFAULT '', balance INTEGER NOT NULL DEFAULT 0, hold INTEGER NOT NULL DEFAULT 0, pending_rewards_json TEXT NOT NULL DEFAULT '[]', last_task_at REAL NOT NULL DEFAULT 0)")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "referrer_id" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN referrer_id TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE TABLE IF NOT EXISTS withdrawals (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, username TEXT NOT NULL DEFAULT '', amount INTEGER NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS idempotency (idem_key TEXT PRIMARY KEY, request_id TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS user_tasks (user_id TEXT NOT NULL, task_id INTEGER NOT NULL, status TEXT NOT NULL, time_label TEXT NOT NULL, PRIMARY KEY (user_id, task_id))")
        conn.execute("CREATE TABLE IF NOT EXISTS user_task_meta (user_id TEXT NOT NULL, task_id INTEGER NOT NULL, started_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (user_id, task_id))")
        conn.execute("CREATE TABLE IF NOT EXISTS referral_rewards (referrer_id TEXT NOT NULL, referred_id TEXT NOT NULL, bonus INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'hold', created_at REAL NOT NULL DEFAULT 0, PRIMARY KEY (referrer_id, referred_id))")

def normalize_username(value: str | None) -> str:
    return (value or "").strip().lstrip("@").lower()

def format_leader_name(username: str | None, user_id: str) -> str:
    uname = normalize_username(username)
    if uname and not uname.isdigit():
        return f"@{uname}"
    tail = (user_id or "").strip()[-4:]
    return f"user_{tail}" if tail else "игрок"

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

def backup_sqlite_to_telegram(caption: str = "Krono Stars авто-бэкап") -> bool:
    if not os.path.exists(DB_PATH):
        return False
    tmp_dir = tempfile.mkdtemp(prefix="krono_bak_")
    bak_path = os.path.join(tmp_dir, "krono_stars_backup.db")
    try:
        with STATE_LOCK:
            src = sqlite3.connect(DB_PATH)
            dst = sqlite3.connect(bak_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument"
        with open(bak_path, "rb") as f:
            r = httpx.post(
                url,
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

def register_webhook_on_startup() -> None:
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
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

def is_channel_member(chat_id: str, user_id: int) -> bool:
    data = send_telegram("getChatMember", {"chat_id": chat_id, "user_id": user_id})
    if not data or not data.get("ok"):
        return False
    return (data.get("result") or {}).get("status") in {"member", "administrator", "creator"}

def load_user_locked(conn: sqlite3.Connection, uid: str, uname: str = "") -> dict:
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO users (user_id, username, referrer_id, balance, hold, pending_rewards_json, last_task_at) VALUES (?, ?, '', 0, 0, '[]', 0)", (uid, uname))
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
    pending = json.loads(row["pending_rewards_json"] or "[]")
    username = uname or row["username"] or ""
    if uname and uname != row["username"]:
        conn.execute("UPDATE users SET username = ? WHERE user_id = ?", (uname, uid))
    return {"user_id": uid, "username": username, "referrer_id": row["referrer_id"] or "", "balance": int(row["balance"]), "hold": int(row["hold"]), "pending_rewards": pending, "last_task_at": float(row["last_task_at"] or 0)}

def save_user_locked(conn: sqlite3.Connection, u: dict) -> None:
    conn.execute("UPDATE users SET username = ?, referrer_id = ?, balance = ?, hold = ?, pending_rewards_json = ?, last_task_at = ? WHERE user_id = ?", (u.get("username", ""), u.get("referrer_id", ""), int(u.get("balance", 0)), int(u.get("hold", 0)), json.dumps(u.get("pending_rewards") or []), float(u.get("last_task_at", 0)), u["user_id"]))

def release_matured_rewards(u: dict, now: float | None = None) -> int:
    now = time.time() if now is None else now
    still_locked, released_total = [], 0
    for entry in u.get("pending_rewards") or []:
        amt, release_at = int(entry.get("amount", 0)), float(entry.get("release_at", 0))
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
    return min((float(x.get("release_at", 0)) for x in pending if int(x.get("amount", 0)) > 0), default=None)

def grant_referral_share_locked(conn: sqlite3.Connection, referred_user: dict, earned_reward: int, now: float) -> tuple[str | None, int]:
    ref_uid = (referred_user.get("referrer_id") or "").strip()
    referred_uid = referred_user["user_id"]
    if not ref_uid or ref_uid == referred_uid or earned_reward <= 0 or REF_SHARE_RATE <= 0:
        return None, 0
    share = max(1, int(earned_reward * REF_SHARE_RATE))
    ref_u = load_user_locked(conn, ref_uid)
    release_matured_rewards(ref_u, now)
    ref_u["hold"] += share
    ref_u["pending_rewards"].append({"amount": share, "release_at": now + TASK_HOLD_SECONDS})
    save_user_locked(conn, ref_u)
    conn.execute(
        "INSERT INTO referral_rewards (referrer_id, referred_id, bonus, status, created_at) VALUES (?, ?, ?, 'hold', ?) "
        "ON CONFLICT(referrer_id, referred_id) DO UPDATE SET bonus = referral_rewards.bonus + excluded.bonus, status = 'hold'",
        (ref_uid, referred_uid, share, now),
    )
    return ref_uid, share

def build_referrals_summary(conn: sqlite3.Connection, uid: str) -> tuple[list[dict], int, int]:
    rows = conn.execute(
        "SELECT u.user_id, u.username, COALESCE(rr.bonus, 0) AS bonus, COALESCE(rr.status, 'active') AS status "
        "FROM users u LEFT JOIN referral_rewards rr ON rr.referrer_id = u.referrer_id AND rr.referred_id = u.user_id "
        "WHERE u.referrer_id = ?",
        (uid,),
    ).fetchall()
    items = [{"user_id": r["user_id"], "username": r["username"] or r["user_id"], "bonus": int(r["bonus"]), "status": r["status"]} for r in rows]
    total_bonus = sum(x["bonus"] for x in items)
    return items, len(items), total_bonus

def build_user_tasks(conn: sqlite3.Connection, uid: str) -> list[dict]:
    rows = conn.execute("SELECT task_id, status, time_label FROM user_tasks WHERE user_id = ?", (uid,)).fetchall()
    progress_map = {int(r["task_id"]): {"status": r["status"], "time": r["time_label"]} for r in rows}
    return [{**t, "status": progress_map.get(t["id"], {}).get("status", "todo"), "time": progress_map.get(t["id"], {}).get("time", t["time"])} for t in TASKS]

def build_leaders_payload(conn: sqlite3.Connection, now: float) -> dict:
    week_cutoff = now - 7 * 86400
    all_rows, week_rows = [], []
    for r in conn.execute("SELECT * FROM users").fetchall():
        u = {"user_id": r["user_id"], "username": r["username"], "balance": int(r["balance"]), "hold": int(r["hold"]), "pending_rewards": json.loads(r["pending_rewards_json"] or "[]"), "last_task_at": float(r["last_task_at"] or 0)}
        if release_matured_rewards(u, now) > 0:
            save_user_locked(conn, u)
        stars = int(u["balance"]) + int(u["hold"])
        if stars > 0:
            entry = {"name": format_leader_name(u.get("username"), u["user_id"]), "stars": stars}
            all_rows.append(entry)
            if u["last_task_at"] >= week_cutoff:
                week_rows.append(entry)
    all_rows.sort(key=lambda x: x["stars"], reverse=True)
    week_rows.sort(key=lambda x: x["stars"], reverse=True)
    for i, item in enumerate(all_rows[:20], start=1):
        item["rank"] = i
    for i, item in enumerate(week_rows[:20], start=1):
        item["rank"] = i
    return {"all": all_rows[:20], "week": week_rows[:20]}

def decide_withdrawal_locked(conn: sqlite3.Connection, req_id: str, action: str) -> tuple[str, str, str]:
    row = conn.execute("SELECT * FROM withdrawals WHERE id = ?", (req_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Заявка не найдена")
    if row["status"] != "pending":
        raise HTTPException(409, "Заявка уже обработана")
    u = load_user_locked(conn, row["user_id"], row["username"] or "")
    amount = int(row["amount"])
    if action == "approve":
        u["hold"] = max(0, u["hold"] - amount)
        status, msg = "approved", f"Заявка #{req_id} на {amount} ★ одобрена."
    elif action == "reject":
        u["hold"] = max(0, u["hold"] - amount)
        u["balance"] += amount
        status, msg = "rejected", f"Заявка #{req_id} на {amount} ★ отклонена, звёзды возвращены."
    else:
        raise HTTPException(400, "Неизвестное действие")
    save_user_locked(conn, u)
    conn.execute("UPDATE withdrawals SET status = ? WHERE id = ?", (status, req_id))
    return status, msg, row["user_id"]
@app.post("/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(header_secret, WEBHOOK_SECRET):
            raise HTTPException(403, "Invalid webhook secret")
    try:
        update = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    if not isinstance(update, dict):
        raise HTTPException(400, "Invalid update payload")

    callback = update.get("callback_query")
    if callback:
        cb_id = str(callback.get("id") or "")
        from_user = callback.get("from") or {}
        data = str(callback.get("data") or "")
        msg_obj = callback.get("message") or {}
        chat_id = (msg_obj.get("chat") or {}).get("id")
        message_id = msg_obj.get("message_id")
        orig_text = msg_obj.get("text") or ""
        if data == "rules":
            if chat_id is not None:
                send_telegram("sendMessage", {"chat_id": chat_id, "text": RULES_TEXT})
            send_telegram("answerCallbackQuery", {"callback_query_id": cb_id})
            return {"ok": True}
        if data.startswith("wd:"):
            parts = data.split(":")
            if len(parts) == 3:
                _, action, req_id = parts
                if not is_admin_user(from_user):
                    send_telegram("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Нет прав администратора", "show_alert": True})
                    return {"ok": True}
                try:
                    with STATE_LOCK, get_db() as conn:
                        status, user_msg, target_uid = decide_withdrawal_locked(conn, req_id, action)
                    send_telegram("sendMessage", {"chat_id": target_uid, "text": user_msg})
                    if chat_id is not None and message_id is not None:
                        label = "ОДОБРЕНО" if status == "approved" else "ОТКЛОНЕНО"
                        send_telegram("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": f"{orig_text}\n\nСтатус: {label}"})
                    send_telegram("answerCallbackQuery", {"callback_query_id": cb_id, "text": user_msg})
                except HTTPException as exc:
                    send_telegram("answerCallbackQuery", {"callback_query_id": cb_id, "text": str(exc.detail), "show_alert": True})
                return {"ok": True}
        send_telegram("answerCallbackQuery", {"callback_query_id": cb_id})
        return {"ok": True}

    message = update.get("message") or update.get("edited_message")
    if not message:
        return {"ok": True}
    text = (message.get("text") or "").strip()
    chat_id = (message.get("chat") or {}).get("id")
    from_user = message.get("from") or {}
    uid = str(from_user.get("id") or "")
    uname = normalize_username(from_user.get("username"))
    if not uid or chat_id is None:
        return {"ok": True}

    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        payload_arg = parts[1].strip() if len(parts) > 1 else ""
        ref_uid = payload_arg[4:].strip() if payload_arg.startswith("ref_") and payload_arg[4:].strip().isdigit() and payload_arg[4:].strip() != uid else ""
        with STATE_LOCK, get_db() as conn:
            u = load_user_locked(conn, uid, uname)
            if ref_uid and not u.get("referrer_id"):
                u["referrer_id"] = ref_uid
                save_user_locked(conn, u)
        winter_note = " · ❄ Winter Edition" if WINTER_THEME else ""
        share_pct = int(round(REF_SHARE_RATE * 100))
        reply_text = f"Krono Stars{winter_note}\n\nЗарабатывай ★ за задания и приглашения.\nРефералка: {share_pct}% с дохода друга (в холд 48ч).\nКанал: @krono_stars_channel\nПоддержка: @Krono_Stars_support"
        rows = []
        if WEBAPP_URL:
            rows.append([{"text": "Открыть Krono Stars", "web_app": {"url": WEBAPP_URL}}])
        rows.append([{"text": "Канал ↗", "url": "https://t.me/krono_stars_channel"}, {"text": "Поддержка ↗", "url": "https://t.me/Krono_Stars_support"}])
        rows.append([{"text": "Правила", "callback_data": "rules"}])
        send_telegram("sendMessage", {"chat_id": chat_id, "text": reply_text, "reply_markup": {"inline_keyboard": rows}})
    return {"ok": True}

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

@app.get("/")
def root_health():
    return {"ok": True, "service": "krono-stars-api"}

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
        wd_rows = conn.execute("SELECT id, user_id, username, amount, mode, status FROM withdrawals WHERE user_id = ?", (uid,)).fetchall()
        user_items = [dict(r) for r in wd_rows]
        balance, hold, release_at, last_task_at = u["balance"], u["hold"], next_reward_release_at(u), u.get("last_task_at", 0)
        tasks = build_user_tasks(conn, uid)
        referrals, referrals_count, referrals_bonus = build_referrals_summary(conn, uid)
        leaders_payload = build_leaders_payload(conn, now)
    return {
        "theme": "winter" if WINTER_THEME else "default",
        "balance": balance,
        "hold": hold,
        "hold_release_at": release_at,
        "last_task_at": last_task_at,
        "task_hold_hours": 48,
        "is_admin": is_admin_user(tg_user),
        "tasks": tasks,
        "referrals": referrals,
        "referrals_count": referrals_count,
        "referrals_bonus": referrals_bonus,
        "withdrawals": list(reversed(user_items)),
        "leaders": leaders_payload,
    }

@app.get("/leaders")
def leaders(period: str = "all"):
    now = time.time()
    with STATE_LOCK, get_db() as conn:
        payload = build_leaders_payload(conn, now)
    key = "week" if period == "week" else "all"
    return {"rows": payload[key]}

@app.post("/tasks/check")
def check_task(req: TaskCheckReq):
    tg_user = verify_init_data(req.init_data)
    uid, uname = str(tg_user["id"]), normalize_username(tg_user.get("username"))
    task = next((t for t in TASKS if t["id"] == req.task_id), None)
    if not task:
        raise HTTPException(404, "Задание не найдено")
    now = time.time()
    kind = task.get("kind", "subscribe")
    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        if release_matured_rewards(u, now) > 0:
            save_user_locked(conn, u)
        existing = conn.execute("SELECT status, time_label FROM user_tasks WHERE user_id = ? AND task_id = ?", (uid, task["id"])).fetchone()
        if existing and existing["status"] == "done":
            return {"status": "done", "time": "выполнено", "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "message": "Уже засчитано"}
        if kind == "referral_milestone":
            req_refs = int(task.get("required_referrals", 1))
            ref_count = int(conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE referrer_id = ?", (uid,)).fetchone()["cnt"])
            if ref_count < req_refs:
                return {"status": "todo", "time": f"{ref_count}/{req_refs}", "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "message": f"Нужно пригласить друзей: {ref_count}/{req_refs}"}
        if kind == "visit_hold":
            delay_sec = int(task.get("delay_sec", 20))
            meta_row = conn.execute("SELECT started_at FROM user_task_meta WHERE user_id = ? AND task_id = ?", (uid, task["id"])).fetchone()
            if not meta_row or float(meta_row["started_at"] or 0) <= 0:
                conn.execute("INSERT INTO user_task_meta (user_id, task_id, started_at) VALUES (?, ?, ?) ON CONFLICT(user_id, task_id) DO UPDATE SET started_at = excluded.started_at", (uid, task["id"], now))
                conn.execute("INSERT INTO user_tasks (user_id, task_id, status, time_label) VALUES (?, ?, 'pending', ?) ON CONFLICT(user_id, task_id) DO UPDATE SET status = excluded.status, time_label = excluded.time_label", (uid, task["id"], f"ждём {delay_sec}с"))
                return {"status": "pending", "time": f"ждём {delay_sec}с", "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "message": f"Переход зафиксирован, проверь через {delay_sec} сек"}
            elapsed = now - float(meta_row["started_at"])
            if elapsed < delay_sec:
                left = max(1, int(delay_sec - elapsed))
                return {"status": "pending", "time": f"ещё {left}с", "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "message": f"Подожди ещё {left} сек и нажми проверить"}

    if kind in {"subscribe", "subscribe_react"} and not is_channel_member(task["chat_id"], int(tg_user["id"])):
        return {"status": "todo", "time": "нет подписки", "message": "Сначала подпишись на канал"}

    reward = int(task.get("reward", 0))
    ref_notify = (None, 0)
    with STATE_LOCK, get_db() as conn:
        u = load_user_locked(conn, uid, uname)
        release_matured_rewards(u, now)
        existing = conn.execute("SELECT status, time_label FROM user_tasks WHERE user_id = ? AND task_id = ?", (uid, task["id"])).fetchone()
        if existing and existing["status"] == "done":
            save_user_locked(conn, u)
            return {"status": "done", "time": "выполнено", "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "message": "Уже засчитано"}
        u["last_task_at"] = now
        if reward > 0:
            u["hold"] += reward
            u["pending_rewards"].append({"amount": reward, "release_at": now + TASK_HOLD_SECONDS})
            ref_notify = grant_referral_share_locked(conn, u, reward, now)
        save_user_locked(conn, u)
        if kind in {"subscribe_react", "manual_review"}:
            status_val, time_label = "hold", "холд 48ч"
            msg = f"+{reward} ★ в холде на 48 часов" if reward > 0 else "Отправлено на проверку"
        else:
            status_val, time_label = "done", "готово"
            msg = f"+{reward} ★ отправлено в холд на 48ч" if reward > 0 else "Канал открыт"
        conn.execute("INSERT INTO user_tasks (user_id, task_id, status, time_label) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, task_id) DO UPDATE SET status = excluded.status, time_label = excluded.time_label", (uid, task["id"], status_val, time_label))
        res = {"status": status_val, "time": time_label, "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "message": msg}
    if ref_notify[0] and ref_notify[1] > 0:
        send_telegram("sendMessage", {"chat_id": ref_notify[0], "text": f"Друг @{uname or uid} получил +{reward} ★ — тебе начислено 15% (+{ref_notify[1]} ★) в холд на 48ч."})
    return res

@app.post("/withdraw")
def create_withdraw(req: WithdrawReq):
    tg_user = verify_init_data(req.init_data)
    uid, uname, now = str(tg_user["id"]), normalize_username(tg_user.get("username")), time.time()
    with STATE_LOCK, get_db() as conn:
        if req.idempotency_key:
            idem_row = conn.execute("SELECT request_id FROM idempotency WHERE idem_key = ?", (req.idempotency_key,)).fetchone()
            if idem_row:
                wd_row = conn.execute("SELECT id, user_id, username, amount, mode, status FROM withdrawals WHERE id = ?", (idem_row["request_id"],)).fetchone()
                u = load_user_locked(conn, uid, uname)
                if release_matured_rewards(u, now) > 0:
                    save_user_locked(conn, u)
                return {"ok": True, "balance": u["balance"], "hold": u["hold"], "hold_release_at": next_reward_release_at(u), "request": dict(wd_row) if wd_row else None}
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
        item = {"id": req_id, "user_id": uid, "username": uname, "amount": withdraw_amount, "mode": "nft_all" if is_nft_all else "tier", "status": "pending"}
        conn.execute("INSERT INTO withdrawals (id, user_id, username, amount, mode, status) VALUES (?, ?, ?, ?, ?, ?)", (req_id, uid, uname, withdraw_amount, item["mode"], "pending"))
        if req.idempotency_key:
            conn.execute("INSERT OR IGNORE INTO idempotency (idem_key, request_id) VALUES (?, ?)", (req.idempotency_key, req_id))
        balance_after, hold_after, release_at = u["balance"], u["hold"], next_reward_release_at(u)
    send_telegram("sendMessage", {"chat_id": ADMIN_CHAT_ID, "text": f"Заявка на вывод #{req_id}{tier_note}\nПользователь: @{uname or uid}\nСумма к списанию: {withdraw_amount} ★", "reply_markup": {"inline_keyboard": [[{"text": "Одобрить", "callback_data": f"wd:approve:{req_id}"}, {"text": "Отклонить", "callback_data": f"wd:reject:{req_id}"}]]}})
    return {"ok": True, "balance": balance_after, "hold": hold_after, "hold_release_at": release_at, "request": item}

@app.post("/admin/set-balance")
def admin_set_balance(req: SetBalanceReq):
    require_tretyi23(req.init_data)
    if req.balance < 0:
        raise HTTPException(400, "Баланс не может быть отрицательным")
    target_key = normalize_username(req.target)
    with STATE_LOCK, get_db() as conn:
        row = conn.execute("SELECT user_id FROM users WHERE user_id = ? OR lower(username) = ?", (target_key, target_key)).fetchone()
        found_uid = row["user_id"] if row else req.target.strip()
        u = load_user_locked(conn, found_uid, target_key)
        u["balance"] = int(req.balance)
        save_user_locked(conn, u)
        balance_val = u["balance"]
    return {"ok": True, "user_id": found_uid, "balance": balance_val, "message": f"Баланс установлен: {balance_val} ★"}

@app.get("/admin/withdrawals")
def list_admin_withdrawals(init_data: str = ""):
    require_tretyi23(init_data)
    with STATE_LOCK, get_db() as conn:
        items = [dict(r) for r in conn.execute("SELECT id, user_id, username, amount, mode, status FROM withdrawals").fetchall()]
    return {"items": items}

@app.post("/admin/withdrawals/{req_id}/decide")
def decide_withdraw(req_id: str, req: DecideReq):
    require_tretyi23(req.init_data)
    with STATE_LOCK, get_db() as conn:
        status, msg, user_id = decide_withdrawal_locked(conn, req_id, req.action)
    send_telegram("sendMessage", {"chat_id": user_id, "text": msg})
    return {"ok": True, "status": status, "message": msg}

@app.post("/admin/backup")
def trigger_backup(request: Request):
    secret = request.headers.get("X-Backup-Secret", "")
    if not BACKUP_SECRET or not hmac.compare_digest(secret, BACKUP_SECRET):
        raise HTTPException(403, "Forbidden")
    ok = backup_sqlite_to_telegram()
    if not ok:
        raise HTTPException(500, "Backup failed")
    return {"ok": True}
