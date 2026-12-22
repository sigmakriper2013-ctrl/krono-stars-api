import os
import sqlite3
import time

DB_PATH = os.environ.get("DB_PATH", "krono_stars.db")
POLL_INTERVAL_SEC = int(os.environ.get("WORKER_INTERVAL_SEC", "60"))


def check_db_health(db_path: str) -> tuple[bool, str]:
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        integrity = conn.execute("PRAGMA integrity_check;").fetchone()
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
        required = {"users", "user_tasks", "withdrawals"}
        missing = sorted(required - tables)
        if not integrity or integrity[0] != "ok":
            return False, f"integrity_check={integrity}"
        if missing:
            return False, f"missing_tables={missing}"
        users_count = conn.execute("SELECT COUNT(*) FROM users;").fetchone()[0]
        return True, f"ok (users={users_count})"
    finally:
        conn.close()


def main() -> None:
    while True:
        try:
            if os.path.exists(DB_PATH):
                ok, info = check_db_health(DB_PATH)
                print(f"[worker] db={DB_PATH} status={info}", flush=True)
                if not ok:
                    print("[worker] WARNING: DB check failed", flush=True)
            else:
                print(f"[worker] DB not found yet: {DB_PATH}", flush=True)
        except Exception as exc:
            print(f"[worker] error: {exc}", flush=True)
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
