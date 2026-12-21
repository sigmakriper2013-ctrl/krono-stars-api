import hashlib
import hmac
import json
import os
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

STATE_LOCK = threading.Lock()
USERS = {}
WITHDRAWALS = {}
IDEMPOTENCY = {}
USER_TASKS = {}  # (user_id, task_id) -> {"status": ..., "time": ...}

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


def build_user_tasks(uid: str) -> list[dict]:
    result = []
    for t in TASKS:
        progress = USER_TASKS.get((uid, t["id"]), {})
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
    with STATE_LOCK:
        u = USERS.setdefault(uid, {"balance": 0, "hold": 0, "username": uname})
        if uname:
            u["username"] = uname
        user_items = [dict(w) for w in WITHDRAWALS.values() if w["user_id"] == uid]
        balance = u["balance"]
        hold = u["hold"]
        tasks = build_user_tasks(uid)
    return {
        "balance": balance,
        "hold": hold,
        "is_admin": is_admin_user(tg_user),
        "tasks": tasks,
        "withdrawals": list(reversed(user_items)),
        "leaders": {"all": [], "week": []},
    }


@app.get("/leaders")
def leaders(period: str = "all"):
    with STATE_LOCK:
        rows = []
        for uid, u in USERS.items():
            stars = int(u.get("balance", 0)) + int(u.get("hold", 0))
            if stars > 0:
                rows.append({"name": u.get("username") or uid, "stars": stars})
    rows.sort(key=lambda x: x["stars"], reverse=True)
    for i, r in enumerate(rows[:20], start=1):
        r["rank"] = i
    return {"rows": rows[:20]}


@app.post("/tasks/check")
def check_task(req: TaskCheckReq):
    tg_user = verify_init_data(req.init_data)
    uid = str(tg_user["id"])
    task = next((t for t in TASKS if t["id"] == req.task_id), None)
    if not task:
        raise HTTPException(404, "Задание не найдено")

    key = (uid, task["id"])
    with STATE_LOCK:
        current = USER_TASKS.get(key, {"status": "todo"})
        if current.get("status") == "done":
            u = USERS.setdefault(uid, {"balance": 0, "hold": 0, "username": normalize_username(tg_user.get("username"))})
            return {"status": "done", "time": "выполнено", "balance": u["balance"], "message": "Уже засчитано"}

    subscribed = is_channel_member(task["chat_id"], int(tg_user["id"]))
    if not subscribed:
        return {"status": "todo", "time": "нет подписки", "message": "Сначала подпишись на канал"}

    reward = int(task.get("reward", 0))
    with STATE_LOCK:
        current = USER_TASKS.get(key, {"status": "todo"})
        if current.get("status") == "done":
            u = USERS.setdefault(uid, {"balance": 0, "hold": 0, "username": normalize_username(tg_user.get("username"))})
            return {"status": "done", "time": "выполнено", "balance": u["balance"], "message": "Уже засчитано"}

        u = USERS.setdefault(uid, {"balance": 0, "hold": 0, "username": normalize_username(tg_user.get("username"))})
        if task.get("kind") == "subscribe_react":
            USER_TASKS[key] = {"status": "hold", "time": "проверка реакций"}
            if reward > 0:
                u["hold"] += reward
            return {
                "status": "hold",
                "time": "проверка реакций",
                "balance": u["balance"],
                "hold": u["hold"],
                "message": "Подписка есть, награда в холде на проверке реакций",
            }

        USER_TASKS[key] = {"status": "done", "time": "готово"}
        if reward > 0:
            u["balance"] += reward
        return {
            "status": "done",
            "time": "готово",
            "balance": u["balance"],
            "hold": u["hold"],
            "message": f"+{reward} ★" if reward > 0 else "Канал открыт",
        }


@app.post("/withdraw")
def create_withdraw(req: WithdrawReq):
    tg_user = verify_init_data(req.init_data)
    uid = str(tg_user["id"])
    uname = normalize_username(tg_user.get("username"))

    with STATE_LOCK:
        if req.idempotency_key and req.idempotency_key in IDEMPOTENCY:
            existing_id = IDEMPOTENCY[req.idempotency_key]
            item = dict(WITHDRAWALS[existing_id])
            u = USERS.setdefault(uid, {"balance": 0, "hold": 0, "username": uname})
            return {"ok": True, "balance": u["balance"], "hold": u["hold"], "request": item}

        u = USERS.setdefault(uid, {"balance": 0, "hold": 0, "username": uname})
        is_nft_all = req.mode == "nft_all" or int(req.amount) >= NFT_MIN_BALANCE

        if is_nft_all:
            if u["balance"] < NFT_MIN_BALANCE:
                raise HTTPException(400, f"Для NFT нужно минимум {NFT_MIN_BALANCE} ★ на балансе")
            withdraw_amount = int(u["balance"])
        else:
            if req.amount not in ALLOWED_WITHDRAW_TIERS:
                raise HTTPException(400, "Недопустимый пакет")
            if u["balance"] < req.amount:
                raise HTTPException(400, "Недостаточно звёзд")
            withdraw_amount = int(req.amount)

        u["balance"] -= withdraw_amount
        u["hold"] += withdraw_amount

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
        WITHDRAWALS[req_id] = item
        if req.idempotency_key:
            IDEMPOTENCY[req.idempotency_key] = req_id

        balance_after = u["balance"]
        hold_after = u["hold"]
        item_copy = dict(item)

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
    return {"ok": True, "balance": balance_after, "hold": hold_after, "request": item_copy}


@app.post("/admin/set-balance")
def admin_set_balance(req: SetBalanceReq):
    require_tretyi23(req.init_data)
    if req.balance < 0:
        raise HTTPException(400, "Баланс не может быть отрицательным")

    target_key = normalize_username(req.target)
    with STATE_LOCK:
        found_uid = req.target.strip()
        for uid, u in USERS.items():
            if uid == target_key or normalize_username(u.get("username")) == target_key:
                found_uid = uid
                break

        u = USERS.setdefault(found_uid, {"balance": 0, "hold": 0, "username": target_key})
        u["balance"] = int(req.balance)
        balance_val = u["balance"]

    return {"ok": True, "user_id": found_uid, "balance": balance_val, "message": f"Баланс установлен: {balance_val} ★"}


@app.get("/admin/withdrawals")
def list_admin_withdrawals(init_data: str = ""):
    require_tretyi23(init_data)
    with STATE_LOCK:
        items = [dict(w) for w in WITHDRAWALS.values()]
    return {"items": items}


@app.post("/admin/withdrawals/{req_id}/decide")
def decide_withdraw(req_id: str, req: DecideReq):
    require_tretyi23(req.init_data)
    with STATE_LOCK:
        item = WITHDRAWALS.get(req_id)
        if not item:
            raise HTTPException(404, "Заявка не найдена")
        if item["status"] != "pending":
            raise HTTPException(409, "Заявка уже обработана")

        u = USERS.setdefault(item["user_id"], {"balance": 0, "hold": 0, "username": item.get("username", "")})
        if req.action == "approve":
            u["hold"] = max(0, u["hold"] - item["amount"])
            item["status"] = "approved"
            msg = f"Заявка #{req_id} на {item['amount']} ★ одобрена."
        elif req.action == "reject":
            u["hold"] = max(0, u["hold"] - item["amount"])
            u["balance"] += item["amount"]
            item["status"] = "rejected"
            msg = f"Заявка #{req_id} на {item['amount']} ★ отклонена, звёзды возвращены."
        else:
            raise HTTPException(400, "Неизвестное действие")

        user_id = item["user_id"]
        status = item["status"]

    send_telegram("sendMessage", {"chat_id": user_id, "text": msg})
    return {"ok": True, "status": status, "message": msg}
