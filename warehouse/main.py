import os
import time
import pymysql
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Warehouse Service")

# Налаштування підключення до БД та режим роботи через змінні середовища
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_USER = os.getenv("DB_USER", "admin")
DB_PASS = os.getenv("DB_PASS", "Lab6Pass123!")
DB_NAME = os.getenv("DB_NAME", "warehouse")
# NAIVE_MODE=1 вмикає схему check-then-act (SELECT + пауза 0.2 с + UPDATE) для сценарію 1.2
NAIVE_MODE = os.getenv("NAIVE_MODE", "0") == "1"


def get_conn():
    """Створює з'єднання з базою даних складу."""
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def init_db():
    """Створює базу даних та необхідні таблиці при запуску сервісу."""
    root_conn = pymysql.connect(host=DB_HOST, user=DB_USER, password=DB_PASS, autocommit=True)
    with root_conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS {DB_NAME}")
    root_conn.close()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS products (
                    id VARCHAR(32) PRIMARY KEY,
                    name VARCHAR(128) NOT NULL,
                    price INT NOT NULL,
                    stock INT NOT NULL
                )
            """)
            # Журнал 2PC-транзакцій учасника (PREPARED / COMMITTED / ABORTED) у БД
            cur.execute("""
                CREATE TABLE IF NOT EXISTS warehouse_tx (
                    tx_id VARCHAR(64) PRIMARY KEY,
                    product VARCHAR(32) NOT NULL,
                    qty INT NOT NULL,
                    state VARCHAR(16) NOT NULL
                )
            """)
            cur.execute("SELECT COUNT(*) AS cnt FROM products")
            if cur.fetchone()["cnt"] == 0:
                cur.execute(
                    "INSERT INTO products (id, name, price, stock) VALUES ('p1', 'Зарядна станція', 1000, 10)"
                )
        conn.commit()
    finally:
        conn.close()


@app.on_event("startup")
def startup_event():
    """Чекає готовності RDS та ініціалізує схему."""
    for _ in range(15):
        try:
            init_db()
            return
        except Exception:
            time.sleep(2)


class ReserveReq(BaseModel):
    product: str
    qty: int


@app.post("/reset")
def reset_data():
    """Повертає залишки товару та журнал транзакцій складу до початкового стану."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM warehouse_tx")
            cur.execute("DELETE FROM products")
            cur.execute(
                "INSERT INTO products (id, name, price, stock) VALUES ('p1', 'Зарядна станція', 1000, 10)"
            )
        conn.commit()
        return {"status": "ok"}
    finally:
        conn.close()


@app.get("/stock")
def get_stock():
    """Повертає поточні залишки та ціни товарів."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, stock, price FROM products")
            rows = cur.fetchall()
            return {
                "stock": {r["id"]: r["stock"] for r in rows},
                "prices": {r["id"]: r["price"] for r in rows},
            }
    finally:
        conn.close()


@app.post("/reserve")
def reserve_item(req: ReserveReq):
    """Рівень 1: резервує товар (атомарно або наївно при NAIVE_MODE=1)."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            if NAIVE_MODE:
                # Наївний підхід check-then-act: окремий SELECT, пауза та окремий UPDATE
                cur.execute("SELECT stock, price FROM products WHERE id = %s", (req.product,))
                row = cur.fetchone()
                if not row or row["stock"] < req.qty:
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="out_of_stock")
                time.sleep(0.2)
                cur.execute("UPDATE products SET stock = stock - %s WHERE id = %s", (req.qty, req.product))
                conn.commit()
                return {"status": "reserved", "price": row["price"]}

            # Атомарна перевірка і зміна залишку в одному запиті на боці БД
            cur.execute(
                "UPDATE products SET stock = stock - %s WHERE id = %s AND stock >= %s",
                (req.qty, req.product, req.qty),
            )
            if cur.rowcount == 0:
                conn.rollback()
                raise HTTPException(status_code=409, detail="out_of_stock")
            cur.execute("SELECT price FROM products WHERE id = %s", (req.product,))
            row = cur.fetchone()
        conn.commit()
        return {"status": "reserved", "price": row["price"]}
    finally:
        conn.close()


@app.post("/release")
def release_item(req: ReserveReq):
    """Рівень 1: повертає зарезервований товар на склад."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE products SET stock = stock + %s WHERE id = %s", (req.qty, req.product))
        conn.commit()
        return {"status": "released"}
    finally:
        conn.close()


@app.post("/tx/{tx_id}/prepare")
def tx_prepare(tx_id: str, req: ReserveReq):
    """Рівень 2 (Фаза 1): атомарно утримує товар і фіксує стан PREPARED або голосує NO."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM warehouse_tx WHERE tx_id = %s", (tx_id,))
            existing = cur.fetchone()
            if existing:
                conn.commit()
                return {"vote": "YES"} if existing["state"] in ("PREPARED", "COMMITTED") else {"vote": "NO"}

            cur.execute(
                "UPDATE products SET stock = stock - %s WHERE id = %s AND stock >= %s",
                (req.qty, req.product, req.qty),
            )
            if cur.rowcount == 0:
                cur.execute(
                    "INSERT INTO warehouse_tx (tx_id, product, qty, state) VALUES (%s, %s, %s, 'ABORTED')",
                    (tx_id, req.product, req.qty),
                )
                conn.commit()
                return {"vote": "NO", "reason": "out_of_stock"}

            cur.execute(
                "INSERT INTO warehouse_tx (tx_id, product, qty, state) VALUES (%s, %s, %s, 'PREPARED')",
                (tx_id, req.product, req.qty),
            )
        conn.commit()
        return {"vote": "YES"}
    finally:
        conn.close()


@app.post("/tx/{tx_id}/commit")
def tx_commit(tx_id: str):
    """Рівень 2 (Фаза 2): остаточно фіксує транзакцію зі станом COMMITTED."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM warehouse_tx WHERE tx_id = %s FOR UPDATE", (tx_id,))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                raise HTTPException(status_code=404, detail="unknown_tx")
            if row["state"] == "PREPARED":
                cur.execute("UPDATE warehouse_tx SET state = 'COMMITTED' WHERE tx_id = %s", (tx_id,))
                conn.commit()
                return {"state": "COMMITTED"}
        conn.commit()
        return {"state": row["state"]}
    finally:
        conn.close()


@app.post("/tx/{tx_id}/abort")
def tx_abort(tx_id: str):
    """Рівень 2 (Фаза 2): повертає товар та переводить транзакцію у стан ABORTED."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT product, qty, state FROM warehouse_tx WHERE tx_id = %s FOR UPDATE", (tx_id,))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                raise HTTPException(status_code=404, detail="unknown_tx")
            if row["state"] == "PREPARED":
                cur.execute(
                    "UPDATE products SET stock = stock + %s WHERE id = %s",
                    (row["qty"], row["product"]),
                )
                cur.execute("UPDATE warehouse_tx SET state = 'ABORTED' WHERE tx_id = %s", (tx_id,))
                conn.commit()
                return {"state": "ABORTED"}
        conn.commit()
        return {"state": row["state"]}
    finally:
        conn.close()


@app.get("/tx/{tx_id}")
def tx_status(tx_id: str):
    """Повертає поточний стан транзакції учасника."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM warehouse_tx WHERE tx_id = %s", (tx_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="unknown_tx")
            return {"state": row["state"]}
    finally:
        conn.close()
