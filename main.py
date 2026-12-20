import hashlib
import hmac
import json
import os
from urllib.parse import parse_qsl

import asyncpg
import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://sigmakriper2013-ctrl.github.io")

app = FastAPI(title="Krono Stars API")

origins = [o.strip() for o in ALLOWED_ORIGIN.split(",") if o.strip()]
if "https://sigmakriper2013-ctrl.github.io" not in origins:
    origins.append("https://sigmakriper2013-ctrl.github.io")

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

pool: asyncpg.Pool | None = None


def calc_level(balance: int) -> str:
    if balance >= 10000:
        return "Легенда"
    if balance >= 3000:
        return "Ветеран"
    if balance >= 1000:
        return "Участник"
    return "Новичок"


def verify_init_data(init_data: str) -> dict:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing initData")

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing hash")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid initData signature")

    user_raw = pairs.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Missing user payload")
    return json.loads(user_raw)


@app.on_event("startup")
async def startup() -> None:
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)


@app.on_event("shutdown")
async def shutdown() -> None:
    if pool:
        await pool.close()


@app.get("/health")
async def health() -> dict:
    return {"ok": True}


@app.get("/bootstrap")
async def bootstrap(x_telegram_init_data: str = Header(default="")) -> dict:
    tg_user = verify_init_data(x_telegram_init_data)
    tg_id = int(tg_user["id"])
    username = tg_user.get("username")
    first_name = tg_user.get("first_name") or "User"

    assert pool is not None
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (tg_id, username, first_name)
            VALUES ($1, $2, $3)
            ON CONFLICT (tg_id) DO UPDATE
            SET username = EXCLUDED.username, first_name = EXCLUDED.first_name
            """,
            tg_id,
            username,
            first_name,
        )
        user_row = await conn.fetchrow(
            "SELECT tg_id, username, first_name, balance, hold, strikes FROM users WHERE tg_id = $1",
            tg_id,
        )
        tasks = await conn.fetch(
            """
            SELECT t.id, t.title, t.meta, t.url, t.reward, t.hold_seconds,
                   COALESCE(ut.status, 'todo') AS status,
                   COALESCE(ut.progress, 0) AS progress,
                   ut.hold_until
            FROM tasks t
            LEFT JOIN user_tasks ut ON ut.task_id = t.id AND ut.tg_id = $1
            WHERE t.is_active = TRUE
            ORDER BY t.id
            """,
            tg_id,
        )
        leaders_rows = await conn.fetch(
            """
            SELECT tg_id, username, first_name, balance
            FROM users
            ORDER BY balance DESC
            LIMIT 20
            """
        )

    user_dict = dict(user_row)
    balance = int(user_dict.get("balance") or 0)
    hold = int(user_dict.get("hold") or 0)

    leaders = [
        {
            "rank": idx + 1,
            "name": f"@{r['username']}" if r["username"] else (r["first_name"] or f"id:{r['tg_id']}"),
            "sub": "Участник",
            "stars": int(r["balance"] or 0),
        }
        for idx, r in enumerate(leaders_rows)
    ]

    return {
        "user": user_dict,
        "balance": balance,
        "hold": hold,
        "goal": 3000,
        "level": calc_level(balance),
        "referrals": [],
        "referrals_count": 0,
        "tasks": [dict(r) for r in tasks],
        "leaders": {"all": leaders, "week": leaders},
    }


@app.get("/leaders")
async def get_leaders(period: str = "all") -> dict:
    assert pool is not None
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT tg_id, username, first_name, balance FROM users ORDER BY balance DESC LIMIT 20"
        )
    data = [
        {
            "rank": idx + 1,
            "name": f"@{r['username']}" if r["username"] else (r["first_name"] or f"id:{r['tg_id']}"),
            "sub": "Участник",
            "stars": int(r["balance"] or 0),
        }
        for idx, r in enumerate(rows)
    ]
    return {"period": period, "rows": data}


class WithdrawRequest(BaseModel):
    amount: int
    init_data: str | None = None


async def _process_withdraw(amount: int, init_data_header: str) -> dict:
    tg_user = verify_init_data(init_data_header)
    tg_id = int(tg_user["id"])
    if amount < 100:
        raise HTTPException(status_code=400, detail="Minimum withdrawal is 100")

    assert pool is not None
    async with pool.acquire() as conn:
        async with conn.transaction():
            updated = await conn.fetchrow(
                """
                UPDATE users
                SET balance = balance - $2
                WHERE tg_id = $1 AND balance >= $2
                RETURNING balance, hold
                """,
                tg_id,
                amount,
            )
            if not updated:
                raise HTTPException(status_code=400, detail="Insufficient balance")

            withdrawal = await conn.fetchrow(
                """
                INSERT INTO withdrawals (tg_id, amount, status)
                VALUES ($1, $2, 'pending')
                RETURNING id, amount, status, created_at
                """,
                tg_id,
                amount,
            )
            await conn.execute(
                """
                INSERT INTO ledger (tg_id, amount, bucket, reason, ref_id)
                VALUES ($1, $2, 'balance', 'withdrawal_request', $3)
                """,
                tg_id,
                -amount,
                str(withdrawal["id"]),
            )

    new_balance = int(updated["balance"])
    return {
        "withdrawal": dict(withdrawal),
        "balance": new_balance,
        "hold": int(updated["hold"]),
        "level": calc_level(new_balance),
    }


@app.post("/withdrawals")
async def create_withdrawal(
    body: WithdrawRequest,
    x_telegram_init_data: str = Header(default=""),
) -> dict:
    return await _process_withdraw(body.amount, x_telegram_init_data or (body.init_data or ""))


@app.post("/withdraw")
async def create_withdrawal_alias(
    body: WithdrawRequest,
    x_telegram_init_data: str = Header(default=""),
) -> dict:
    return await _process_withdraw(body.amount, x_telegram_init_data or (body.init_data or ""))


class TaskCheckBody(BaseModel):
    task_id: int
    init_data: str | None = None


async def _process_task_check(task_id: int, init_data_header: str) -> dict:
    tg_user = verify_init_data(init_data_header)
    tg_id = int(tg_user["id"])

    assert pool is not None
    async with pool.acquire() as conn:
        task = await conn.fetchrow(
            "SELECT id, chat_id, reward, hold_seconds FROM tasks WHERE id = $1 AND is_active = TRUE",
            task_id,
        )
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getChatMember",
                params={"chat_id": task["chat_id"], "user_id": tg_id},
            )
        data = resp.json()
        status = (data.get("result") or {}).get("status")
        if not data.get("ok") or status not in {"member", "administrator", "creator"}:
            raise HTTPException(status_code=400, detail="Subscription not confirmed")

        async with conn.transaction():
            existing = await conn.fetchrow(
                "SELECT status FROM user_tasks WHERE tg_id = $1 AND task_id = $2",
                tg_id,
                task_id,
            )
            if existing and existing["status"] in {"hold", "done"}:
                return {"status": existing["status"]}

            await conn.execute(
                """
                INSERT INTO user_tasks (tg_id, task_id, status, progress, hold_until, updated_at)
                VALUES ($1, $2, 'hold', 50, NOW() + make_interval(secs => $3), NOW())
                ON CONFLICT (tg_id, task_id) DO UPDATE
                SET status = 'hold', progress = 50, hold_until = NOW() + make_interval(secs => $3), updated_at = NOW()
                """,
                tg_id,
                task_id,
                int(task["hold_seconds"]),
            )
            updated_user = await conn.fetchrow(
                "UPDATE users SET hold = hold + $2 WHERE tg_id = $1 RETURNING balance, hold",
                tg_id,
                int(task["reward"]),
            )
            await conn.execute(
                """
                INSERT INTO ledger (tg_id, amount, bucket, reason, ref_id)
                VALUES ($1, $2, 'hold', 'task_hold', $3)
                """,
                tg_id,
                int(task["reward"]),
                str(task_id),
            )

    bal = int(updated_user["balance"])
    return {
        "status": "hold",
        "progress": 50,
        "time": "Холд 48ч • Антифрод",
        "balance": bal,
        "hold": int(updated_user["hold"]),
        "level": calc_level(bal),
    }


@app.post("/tasks/check")
async def check_task_body(
    body: TaskCheckBody,
    x_telegram_init_data: str = Header(default=""),
) -> dict:
    return await _process_task_check(body.task_id, x_telegram_init_data or (body.init_data or ""))


@app.post("/tasks/{task_id}/check")
async def check_task(
    task_id: int,
    x_telegram_init_data: str = Header(default=""),
) -> dict:
    return await _process_task_check(task_id, x_telegram_init_data)
