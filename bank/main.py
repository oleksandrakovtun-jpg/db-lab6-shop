import os
import time
import pymysql
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Bank Service")

# Конфігурація підключення до БД банку через змінні середовища
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_USER = os.getenv("DB_USER", "admin")
DB_PASS = os.getenv("DB_PASS", "Lab6Pass123!")
DB_NAME = os.getenv("DB_NAME", "bank")


def get_conn():
    """Створює з'єднання з базою даних банку."""
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def seed_accounts(cur):
    """Ініціалізує рахунки покупців u1-u20 по 1500 грн."""
    for i in range(1, 21):
        uid = f"u{i}"
        cur.execute(
            "INSERT IGNORE INTO accounts (user_id, balance) VALUES (%s, 1500)",
            (uid,),
        )


def init_db():
    """Створює базу даних та таблиці рахунків і 2PC-транзакцій."""
    root_conn = pymysql.connect(host=DB_HOST, user=DB_USER, password=DB_PASS, autocommit=True)
    with root_conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS {DB_NAME}")
    root_conn.close()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS accounts (
                    user_id VARCHAR(32) PRIMARY KEY,
                    balance INT NOT NULL
                )
            """)
            # Журнал 2PC-транзакцій учасника у банку
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bank_tx (
                    tx_id VARCHAR(64) PRIMARY KEY,
                    user_id VARCHAR(32) NOT NULL,
                    amount INT NOT NULL,
                    state VARCHAR(16) NOT NULL
                )
            """)
            seed_accounts(cur)
        conn.commit()
    finally:
        conn.close()


@app.on_event("startup")
def startup_event():
    """Чекає готовності RDS та ініціалізує таблиці."""
    for _ in range(15):
        try:
            init_db()
            return
        except Exception:
            time.sleep(2)


class MoneyReq(BaseModel):
    user: str
    amount: int


@app.post("/reset")
def reset_data():
    """Повертає рахунки u1-u20 до 1500 грн та очищає журнал транзакцій банку."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM bank_tx")
            cur.execute("DELETE FROM accounts")
            seed_accounts(cur)
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@app.get("/balances")
def get_balances():
    """Повертає поточні баланси покупців."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, balance FROM accounts")
            rows = cur.fetchall()
            return {"balances": {r["user_id"]: r["balance"] for r in rows}}
    finally:
        conn.close()


@app.post("/charge")
def charge_money(req: MoneyReq):
    """Рівень 1: атомарно списує кошти при достатньому балансі."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE accounts SET balance = balance - %s WHERE user_id = %s AND balance >= %s",
                (req.amount, req.user, req.amount),
            )
            if cur.rowcount == 0:
                conn.rollback()
                raise HTTPException(status_code=402, detail="insufficient_funds")
        conn.commit()
        return {"status": "charged"}
    finally:
        conn.close()


@app.post("/refund")
def refund_money(req: MoneyReq):
    """Рівень 1: повертає кошти на рахунок покупця."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE accounts SET balance = balance + %s WHERE user_id = %s",
                (req.amount, req.user),
            )
        conn.commit()
        return {"status": "refunded"}
    finally:
        conn.close()


@app.post("/tx/{tx_id}/prepare")
def tx_prepare(tx_id: str, req: MoneyReq):
    """Рівень 2 (Фаза 1): атомарно утримує кошти та зберігає стан PREPARED або голосує NO."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM bank_tx WHERE tx_id = %s", (tx_id,))
            existing = cur.fetchone()
            if existing:
                conn.commit()
                return {"vote": "YES"} if existing["state"] in ("PREPARED", "COMMITTED") else {"vote": "NO"}

            cur.execute(
                "UPDATE accounts SET balance = balance - %s WHERE user_id = %s AND balance >= %s",
                (req.amount, req.user, req.amount),
            )
            if cur.rowcount == 0:
                cur.execute(
                    "INSERT INTO bank_tx (tx_id, user_id, amount, state) VALUES (%s, %s, %s, 'ABORTED')",
                    (tx_id, req.user, req.amount),
                )
                conn.commit()
                return {"vote": "NO", "reason": "insufficient_funds"}

            cur.execute(
                "INSERT INTO bank_tx (tx_id, user_id, amount, state) VALUES (%s, %s, %s, 'PREPARED')",
                (tx_id, req.user, req.amount),
            )
        conn.commit()
        return {"vote": "YES"}
    finally:
        conn.close()


@app.post("/tx/{tx_id}/commit")
def tx_commit(tx_id: str):
    """Рівень 2 (Фаза 2): фіксує транзакцію зі станом COMMITTED."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM bank_tx WHERE tx_id = %s FOR UPDATE", (tx_id,))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                raise HTTPException(status_code=404, detail="unknown_tx")
            if row["state"] == "PREPARED":
                cur.execute("UPDATE bank_tx SET state = 'COMMITTED' WHERE tx_id = %s", (tx_id,))
                conn.commit()
                return {"state": "COMMITTED"}
        conn.commit()
        return {"state": row["state"]}
    finally:
        conn.close()


@app.post("/tx/{tx_id}/abort")
def tx_abort(tx_id: str):
    """Рівень 2 (Фаза 2): повертає утримані кошти та ставить стан ABORTED."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, amount, state FROM bank_tx WHERE tx_id = %s FOR UPDATE", (tx_id,))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                raise HTTPException(status_code=404, detail="unknown_tx")
            if row["state"] == "PREPARED":
                cur.execute(
                    "UPDATE accounts SET balance = balance + %s WHERE user_id = %s",
                    (row["amount"], row["user_id"]),
                )
                cur.execute("UPDATE bank_tx SET state = 'ABORTED' WHERE tx_id = %s", (tx_id,))
                conn.commit()
                return {"state": "ABORTED"}
        conn.commit()
        return {"state": row["state"]}
    finally:
        conn.close()


@app.get("/tx/{tx_id}")
def tx_status(tx_id: str):
    """Повертає поточний стан транзакції в банку."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM bank_tx WHERE tx_id = %s", (tx_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="unknown_tx")
            return {"state": row["state"]}
    finally:
        conn.close()
