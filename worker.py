import asyncio
import os

import asyncpg

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]


async def release_holds(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn:
        due = await conn.fetch(
            """
            SELECT ut.tg_id, ut.task_id, t.reward
            FROM user_tasks ut
            JOIN tasks t ON t.id = ut.task_id
            WHERE ut.status = 'hold' AND ut.hold_until <= NOW()
            """
        )
        for row in due:
            async with conn.transaction():
                updated = await conn.execute(
                    """
                    UPDATE user_tasks
                    SET status = 'done', progress = 100, updated_at = NOW()
                    WHERE tg_id = $1 AND task_id = $2 AND status = 'hold'
                    """,
                    row["tg_id"],
                    row["task_id"],
                )
                if updated != "UPDATE 1":
                    continue
                reward = int(row["reward"])
                await conn.execute(
                    """
                    UPDATE users
                    SET hold = GREATEST(hold - $2, 0), balance = balance + $2
                    WHERE tg_id = $1
                    """,
                    row["tg_id"],
                    reward,
                )
                await conn.execute(
                    """
                    INSERT INTO ledger (tg_id, amount, bucket, reason, ref_id)
                    VALUES ($1, $2, 'hold', 'hold_release', $3)
                    """,
                    row["tg_id"],
                    -reward,
                    str(row["task_id"]),
                )
                await conn.execute(
                    """
                    INSERT INTO ledger (tg_id, amount, bucket, reason, ref_id)
                    VALUES ($1, $2, 'balance', 'hold_release', $3)
                    """,
                    row["tg_id"],
                    reward,
                    str(row["task_id"]),
                )


async def main() -> None:
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)
    try:
        while True:
            await release_holds(pool)
            await asyncio.sleep(60)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
