import os, sqlite3, time
from datetime import datetime, timezone
from typing import Optional
import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHANNEL_REF = os.getenv("CHANNEL_REF", "@krono_stars_channel")
ADMIN_HANDLE = os.getenv("ADMIN_HANDLE", "@Tretyi23")
DB_PATH = os.getenv("DB_PATH", "krono_stars.db")

_admin_raw = ",".join(p for p in (os.getenv("ADMIN_IDS", ""), os.getenv("ADMIN_CHAT_ID", "")) if p)
ADMIN_IDS = {int(x.strip()) for x in _admin_raw.split(",") if x.strip().isdigit()}

app = FastAPI(title="Krono Stars API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

def db():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c

@app.on_event("startup")
def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, balance INTEGER DEFAULT 0, hold INTEGER DEFAULT 0, streak INTEGER DEFAULT 0, referrer_id INTEGER, ref_bonus INTEGER DEFAULT 0, last_seen INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, title TEXT, reward INTEGER DEFAULT 0, url TEXT, channel_ref TEXT, is_own INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS user_tasks(user_id INTEGER, task_id INTEGER, status TEXT DEFAULT 'available', updated_at INTEGER DEFAULT 0, PRIMARY KEY(user_id, task_id));
        CREATE TABLE IF NOT EXISTS withdrawals(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER, status TEXT DEFAULT 'pending', created_at TEXT);
        CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, user_id INTEGER, delta INTEGER, balance_after INTEGER, created_at TEXT);
        """)
        if c.execute("SELECT COUNT(*) n FROM tasks").fetchone()["n"] == 0:
            c.execute("INSERT INTO tasks VALUES(1,'Подписка на Krono Stars Канал',0,'https://t.me/krono_stars_channel',?,1)", (CHANNEL_REF,))
        else:
            c.execute("UPDATE tasks SET reward=0, is_own=1 WHERE id=1")

def uid(x: Optional[str]) -> int:
    if not x or not x.isdigit(): raise HTTPException(400, "Invalid user_id")
    i = int(x)
    now = int(time.time())
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(user_id,last_seen) VALUES(?,?)", (i, now))
        c.execute("UPDATE users SET last_seen=? WHERE user_id=?", (now, i))
    return i

class TaskReq(BaseModel): task_id: int
class WithdrawReq(BaseModel): amount: int
class SetBalReq(BaseModel): user_id: int; balance: int

async def is_member(ref: str, user_id: int) -> tuple[bool, str]:
    if not BOT_TOKEN: return False, "missing_bot_token"
    async with httpx.AsyncClient(timeout=10) as cl:
        r = await cl.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember", params={"chat_id": ref, "user_id": user_id})
    d = r.json() if "json" in r.headers.get("content-type", "") else {}
    if not r.is_success or not d.get("ok"): return False, str(d.get("description") or r.status_code)
    st = (d.get("result") or {}).get("status")
    return st in {"creator", "administrator", "member"} or (st == "restricted" and bool((d.get("result") or {}).get("is_member"))), "ok"

@app.get("/bootstrap")
def bootstrap(x_user_id: Optional[str] = Header(default=None)):
    u = uid(x_user_id)
    with db() as c:
        user = c.execute("SELECT balance,hold,streak,ref_bonus FROM users WHERE user_id=?", (u,)).fetchone()
        tasks = c.execute("SELECT t.id,t.title,t.reward,t.url,t.is_own,COALESCE(ut.status,'available') status FROM tasks t LEFT JOIN user_tasks ut ON ut.task_id=t.id AND ut.user_id=? ORDER BY t.id", (u,)).fetchall()
        refs = [dict(r) for r in c.execute("SELECT user_id,ref_bonus AS earned FROM users WHERE referrer_id=?", (u,))]
        wds = [dict(r) for r in c.execute("SELECT id,amount,status,created_at FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 10", (u,))]
        lb = [dict(r) for r in c.execute("SELECT user_id,balance FROM users WHERE balance>0 ORDER BY balance DESC LIMIT 20")]
    return {"user_id": u, "is_admin": u in ADMIN_IDS, "admin_handle": ADMIN_HANDLE, **dict(user), "tasks": [dict(r) for r in tasks], "referrals": refs, "withdrawals": wds, "leaderboard": lb}

@app.get("/leaderboard")
def leaderboard(period: str = "all"):
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT user_id,balance FROM users WHERE balance>0 ORDER BY balance DESC LIMIT 20")]
    return {"period": period, "items": rows}

@app.post("/tasks/start")
def start_task(b: TaskReq, x_user_id: Optional[str] = Header(default=None)):
    u = uid(x_user_id)
    with db() as c:
        c.execute("INSERT INTO user_tasks(user_id,task_id,status,updated_at) VALUES(?,?, 'pending',?) ON CONFLICT(user_id,task_id) DO UPDATE SET status=CASE WHEN status='done' THEN 'done' ELSE 'pending' END, updated_at=excluded.updated_at", (u, b.task_id, int(time.time())))
    return {"status": "pending"}

@app.post("/tasks/check")
async def check_task(b: TaskReq, x_user_id: Optional[str] = Header(default=None)):
    u = uid(x_user_id)
    with db() as c:
        t = c.execute("SELECT * FROM tasks WHERE id=?", (b.task_id,)).fetchone()
        if not t: raise HTTPException(404, "Task not found")
    ok, reason = await is_member(t["channel_ref"] or CHANNEL_REF, u)
    if not ok:
        return {"status": "pending", "message": f"Подписка не подтверждена ({reason})" if u in ADMIN_IDS else "Подписка не подтверждена"}
    reward = 0 if t["is_own"] else max(0, int(t["reward"] or 0))
    with db() as c:
        c.execute("INSERT INTO user_tasks(user_id,task_id,status,updated_at) VALUES(?,?,'done',?) ON CONFLICT(user_id,task_id) DO UPDATE SET status='done', updated_at=excluded.updated_at", (u, b.task_id, int(time.time())))
        if reward > 0:
            c.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (reward, u))
            ref_id = c.execute("SELECT referrer_id FROM users WHERE user_id=?", (u,)).fetchone()["referrer_id"]
            cut = int(reward * 0.15)
            if ref_id and cut > 0:
                c.execute("UPDATE users SET balance=balance+?, ref_bonus=ref_bonus+? WHERE user_id=?", (cut, cut, ref_id))
    return {"status": "done", "message": "Канал открыт (без награды)" if reward == 0 else f"Начислено +{reward} ★"}

@app.post("/withdrawals")
def create_withdrawal(b: WithdrawReq, x_user_id: Optional[str] = Header(default=None)):
    u = uid(x_user_id)
    if b.amount < 3000: raise HTTPException(400, "Минимум для вывода 3000 ★")
    with db() as c:
        bal = c.execute("SELECT balance FROM users WHERE user_id=?", (u,)).fetchone()["balance"]
        if bal < b.amount: raise HTTPException(400, "Недостаточно звёзд")
        c.execute("UPDATE users SET balance=balance-?, hold=hold+? WHERE user_id=?", (b.amount, b.amount, u))
        c.execute("INSERT INTO withdrawals(user_id,amount,status,created_at) VALUES(?,?,'pending',?)", (u, b.amount, datetime.now(timezone.utc).isoformat()))
    return {"message": "Заявка на вывод создана"}

@app.get("/admin/stats")
def admin_stats(x_user_id: Optional[str] = Header(default=None)):
    if uid(x_user_id) not in ADMIN_IDS: raise HTTPException(403)
    cutoff = int(time.time()) - 300
    with db() as c:
        online = c.execute("SELECT COUNT(*) n FROM users WHERE last_seen>=?", (cutoff,)).fetchone()["n"]
        total = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        pending = [dict(r) for r in c.execute("SELECT id,user_id,amount FROM withdrawals WHERE status='pending' ORDER BY id DESC LIMIT 10")]
    return {"online_5m": online, "total_users": total, "pending": pending}

@app.get("/admin/users/{target}")
def admin_user(target: str, x_user_id: Optional[str] = Header(default=None)):
    if uid(x_user_id) not in ADMIN_IDS: raise HTTPException(403)
    if not target.isdigit(): raise HTTPException(404, "Укажите числовой user_id")
    tid = int(target)
    with db() as c:
        u = c.execute("SELECT user_id,balance FROM users WHERE user_id=?", (tid,)).fetchone()
        if not u: raise HTTPException(404, "Пользователь не найден")
        done = c.execute("SELECT COUNT(*) n FROM user_tasks WHERE user_id=? AND status='done'", (tid,)).fetchone()["n"]
    return {"user_id": u["user_id"], "balance": u["balance"], "completed_count": done}

@app.get("/admin/completions")
def admin_completions(task_id: int = 1, x_user_id: Optional[str] = Header(default=None)):
    if uid(x_user_id) not in ADMIN_IDS: raise HTTPException(403)
    with db() as c:
        cnt = c.execute("SELECT COUNT(*) n FROM user_tasks WHERE task_id=? AND status='done'", (task_id,)).fetchone()["n"]
    return {"task_id": task_id, "count": cnt}

@app.post("/admin/set-balance")
def admin_set_balance(b: SetBalReq, x_user_id: Optional[str] = Header(default=None)):
    a = uid(x_user_id)
    if a not in ADMIN_IDS: raise HTTPException(403)
    nxt = max(0, int(b.balance))
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (b.user_id,))
        cur = c.execute("SELECT balance FROM users WHERE user_id=?", (b.user_id,)).fetchone()["balance"]
        c.execute("UPDATE users SET balance=? WHERE user_id=?", (nxt, b.user_id))
        c.execute("INSERT INTO audit_log(admin_id,user_id,delta,balance_after,created_at) VALUES(?,?,?,?,?)", (a, b.user_id, nxt - cur, nxt, datetime.now(timezone.utc).isoformat()))
    return {"user_id": b.user_id, "balance": nxt}
