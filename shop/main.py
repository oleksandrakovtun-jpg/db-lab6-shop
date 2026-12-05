import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
import boto3
import pymysql
import requests
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Shop Coordinator Service")

# Налаштування підключення до БД, інших сервісів та S3 через змінні середовища
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_USER = os.getenv("DB_USER", "admin")
DB_PASS = os.getenv("DB_PASS", "Lab6Pass123!")
DB_NAME = os.getenv("DB_NAME", "shop")

WAREHOUSE_URL = os.getenv("WAREHOUSE_URL", "http://localhost:8081")
BANK_URL = os.getenv("BANK_URL", "http://localhost:8082")
S3_BUCKET = os.getenv("S3_BUCKET", "")
AWS_REGION = os.getenv("AWS_REGION", "us-east-1")

# USE_2PC=1 вмикає двофазне підтвердження (Рівень 2), USE_2PC=0 — послідовну схему (Рівень 1)
USE_2PC = os.getenv("USE_2PC", "1") == "1"
DECISION_DELAY = int(os.getenv("DECISION_DELAY", "0"))


def get_conn():
    """Створює з'єднання з базою даних магазину."""
    return pymysql.connect(
        host=DB_HOST,
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def get_s3_client():
    """Повертає клієнт S3 з використанням ролі інстансу EC2 (LabInstanceProfile)."""
    return boto3.client("s3", region_name=AWS_REGION)


def init_db():
    """Створює базу даних та таблиці замовлень і журналу координатора 2PC."""
    root_conn = pymysql.connect(host=DB_HOST, user=DB_USER, password=DB_PASS, autocommit=True)
    with root_conn.cursor() as cur:
        cur.execute(f"CREATE DATABASE IF NOT EXISTS {DB_NAME}")
    root_conn.close()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    order_id VARCHAR(64) PRIMARY KEY,
                    user_id VARCHAR(32) NOT NULL,
                    product VARCHAR(32) NOT NULL,
                    qty INT NOT NULL,
                    amount INT NOT NULL,
                    status VARCHAR(16) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            # Журнал транзакцій координатора 2PC: стан STARTED -> рішення COMMIT / ABORT
            cur.execute("""
                CREATE TABLE IF NOT EXISTS tx_log (
                    tx_id VARCHAR(64) PRIMARY KEY,
                    order_id VARCHAR(64) NOT NULL,
                    user_id VARCHAR(32) NOT NULL,
                    product VARCHAR(32) NOT NULL,
                    qty INT NOT NULL,
                    amount INT NOT NULL,
                    state VARCHAR(16) NOT NULL,
                    decision VARCHAR(16) NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                )
            """)
        conn.commit()
    finally:
        conn.close()


def save_receipt_to_s3(order_id: str, user_id: str, product: str, qty: int, amount: int):
    """Записує JSON-чек підтвердженого замовлення у S3 за ключем receipts/<order_id>.json."""
    if not S3_BUCKET:
        return
    receipt = {
        "order_id": order_id,
        "user": user_id,
        "product": product,
        "qty": qty,
        "amount": amount,
        "status": "CONFIRMED",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    s3 = get_s3_client()
    s3.put_object(
        Bucket=S3_BUCKET,
        Key=f"receipts/{order_id}.json",
        Body=json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8"),
        ContentType="application/json",
    )


def upsert_order(order_id: str, user_id: str, product: str, qty: int, amount: int, status: str):
    """Зберігає або оновлює замовлення у таблиці orders."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO orders (order_id, user_id, product, qty, amount, status)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE status = VALUES(status), amount = VALUES(amount)
                """,
                (order_id, user_id, product, qty, amount, status),
            )
        conn.commit()
    finally:
        conn.close()


def set_tx_decision(tx_id: str, decision: str):
    """Записує остаточне рішення координатора (COMMIT або ABORT) у журнал tx_log."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE tx_log SET decision = %s, state = %s WHERE tx_id = %s",
                (decision, decision, tx_id),
            )
        conn.commit()
    finally:
        conn.close()


def send_decision_with_retry(tx_id: str, decision: str):
    """Надсилає COMMIT або ABORT обом учасникам; при недоступності повторює кожні 5 секунд."""
    endpoint = "commit" if decision == "COMMIT" else "abort"
    targets = [f"{WAREHOUSE_URL}/tx/{tx_id}/{endpoint}", f"{BANK_URL}/tx/{tx_id}/{endpoint}"]
    pending = set(targets)

    while pending:
        done = set()
        for url in pending:
            try:
                resp = requests.post(url, timeout=3)
                if resp.status_code in (200, 404):
                    done.add(url)
            except requests.RequestException:
                pass
        pending -= done
        if pending:
            time.sleep(5)


def recover_transactions():
    """Відновлює незавершені 2PC-транзакції з журналу tx_log після перезапуску координатора."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM tx_log WHERE state = 'STARTED' OR decision = 'COMMIT'")
            rows = cur.fetchall()
    finally:
        conn.close()

    for row in rows:
        tx_id = row["tx_id"]
        order_id = row["order_id"]
        if row["state"] == "STARTED" and not row["decision"]:
            # Рішення ще не було зафіксовано до збою — безпечно скасовуємо транзакцію
            set_tx_decision(tx_id, "ABORT")
            upsert_order(order_id, row["user_id"], row["product"], row["qty"], row["amount"], "FAILED")
            threading.Thread(target=send_decision_with_retry, args=(tx_id, "ABORT"), daemon=True).start()
        elif row["decision"] == "COMMIT":
            # Рішення COMMIT вже записано в журнал — доводимо доставку до учасників
            upsert_order(order_id, row["user_id"], row["product"], row["qty"], row["amount"], "CONFIRMED")
            try:
                save_receipt_to_s3(order_id, row["user_id"], row["product"], row["qty"], row["amount"])
            except Exception:
                pass
            threading.Thread(target=send_decision_with_retry, args=(tx_id, "COMMIT"), daemon=True).start()


@app.on_event("startup")
def startup_event():
    """Чекає готовності RDS, ініціалізує таблиці та запускає відновлення після збою."""
    for _ in range(15):
        try:
            init_db()
            if USE_2PC:
                recover_transactions()
            return
        except Exception:
            time.sleep(2)


class CreateOrderReq(BaseModel):
    user: str
    product: str
    qty: int = 1


@app.post("/admin/reset")
def admin_reset():
    """Скидає дані у всіх сервісах (Магазин, Склад, Банк) до початкового стану."""
    try:
        r_wh = requests.post(f"{WAREHOUSE_URL}/reset", timeout=5)
        r_bk = requests.post(f"{BANK_URL}/reset", timeout=5)
        if r_wh.status_code != 200 or r_bk.status_code != 200:
            raise HTTPException(status_code=503, detail="service_unavailable")
    except requests.RequestException:
        raise HTTPException(status_code=503, detail="service_unavailable")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tx_log")
            cur.execute("DELETE FROM orders")
        conn.commit()
    finally:
        conn.close()

    return {"status": "ok"}


@app.get("/orders/{order_id}")
def get_order(order_id: str):
    """Повертає поточний стан замовлення за ідентифікатором."""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE order_id = %s", (order_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="order_not_found")
            return {
                "order_id": row["order_id"],
                "user": row["user_id"],
                "product": row["product"],
                "qty": row["qty"],
                "status": row["status"],
            }
    finally:
        conn.close()


@app.get("/state")
def get_system_state():
    """Збирає зведений стан системи зі Складу, Банку та власної БД замовлень."""
    try:
        wh_resp = requests.get(f"{WAREHOUSE_URL}/stock", timeout=5)
        bk_resp = requests.get(f"{BANK_URL}/balances", timeout=5)
        if wh_resp.status_code != 200 or bk_resp.status_code != 200:
            raise HTTPException(status_code=503, detail="service_unavailable")
    except requests.RequestException:
        raise HTTPException(status_code=503, detail="service_unavailable")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status, COUNT(*) AS cnt FROM orders GROUP BY status")
            counts = {"CONFIRMED": 0, "FAILED": 0, "PENDING": 0}
            for r in cur.fetchall():
                counts[r["status"]] = r["cnt"]
    finally:
        conn.close()

    return {
        "stock": wh_resp.json().get("stock", {}),
        "balances": bk_resp.json().get("balances", {}),
        "orders": counts,
    }


def process_order_level1(req: CreateOrderReq):
    """Обробка замовлення за схемою Рівня 1 (резерв -> списання -> запис і чек)."""
    order_id = str(uuid.uuid4())[:8]
    try:
        stock_info = requests.get(f"{WAREHOUSE_URL}/stock", timeout=5).json()
        price = stock_info.get("prices", {}).get(req.product, 1000)
        amount = price * req.qty

        r_res = requests.post(
            f"{WAREHOUSE_URL}/reserve",
            json={"product": req.product, "qty": req.qty},
            timeout=5,
        )
        if r_res.status_code == 409:
            upsert_order(order_id, req.user, req.product, req.qty, amount, "FAILED")
            raise HTTPException(status_code=409, detail="out_of_stock")
        if r_res.status_code != 200:
            raise HTTPException(status_code=503, detail="service_unavailable")

        r_chg = requests.post(
            f"{BANK_URL}/charge",
            json={"user": req.user, "amount": amount},
            timeout=5,
        )
        if r_chg.status_code == 402:
            # Кошти не списано — повертаємо товар на склад
            requests.post(f"{WAREHOUSE_URL}/release", json={"product": req.product, "qty": req.qty}, timeout=5)
            upsert_order(order_id, req.user, req.product, req.qty, amount, "FAILED")
            raise HTTPException(status_code=402, detail="insufficient_funds")
        if r_chg.status_code != 200:
            requests.post(f"{WAREHOUSE_URL}/release", json={"product": req.product, "qty": req.qty}, timeout=5)
            raise HTTPException(status_code=503, detail="service_unavailable")

        upsert_order(order_id, req.user, req.product, req.qty, amount, "CONFIRMED")
        save_receipt_to_s3(order_id, req.user, req.product, req.qty, amount)
        return {"order_id": order_id, "status": "CONFIRMED"}
    except HTTPException:
        raise
    except requests.RequestException:
        raise HTTPException(status_code=503, detail="service_unavailable")


def process_order_2pc(req: CreateOrderReq):
    """Обробка замовлення за протоколом двофазного підтвердження (2PC, Рівень 2)."""
    order_id = str(uuid.uuid4())[:8]
    tx_id = f"tx-{order_id}"
    try:
        stock_info = requests.get(f"{WAREHOUSE_URL}/stock", timeout=5).json()
        price = stock_info.get("prices", {}).get(req.product, 1000)
        amount = price * req.qty
    except requests.RequestException:
        raise HTTPException(status_code=503, detail="service_unavailable")

    # Фаза 1: записуємо транзакцію зі станом STARTED у журнал координатора
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tx_log (tx_id, order_id, user_id, product, qty, amount, state)
                VALUES (%s, %s, %s, %s, %s, %s, 'STARTED')
                """,
                (tx_id, order_id, req.user, req.product, req.qty, amount),
            )
            cur.execute(
                """
                INSERT INTO orders (order_id, user_id, product, qty, amount, status)
                VALUES (%s, %s, %s, %s, %s, 'PENDING')
                """,
                (order_id, req.user, req.product, req.qty, amount),
            )
        conn.commit()
    finally:
        conn.close()

    # Розсилаємо запити prepare обом учасникам
    wh_vote = None
    wh_reason = None
    bk_vote = None
    bk_reason = None
    wh_unreachable = False
    bk_unreachable = False

    try:
        r_wh = requests.post(
            f"{WAREHOUSE_URL}/tx/{tx_id}/prepare",
            json={"product": req.product, "qty": req.qty},
            timeout=5,
        )
        if r_wh.status_code == 200:
            data = r_wh.json()
            wh_vote = data.get("vote")
            wh_reason = data.get("reason")
        else:
            wh_unreachable = True
    except requests.RequestException:
        wh_unreachable = True

    try:
        r_bk = requests.post(
            f"{BANK_URL}/tx/{tx_id}/prepare",
            json={"user": req.user, "amount": amount},
            timeout=5,
        )
        if r_bk.status_code == 200:
            data = r_bk.json()
            bk_vote = data.get("vote")
            bk_reason = data.get("reason")
        else:
            bk_unreachable = True
    except requests.RequestException:
        bk_unreachable = True

    # Вікно затримки перед прийняттям рішення для імітації збоїв (DECISION_DELAY)
    delay = int(os.getenv("DECISION_DELAY", str(DECISION_DELAY)))
    if delay > 0:
        time.sleep(delay)

    both_yes = (wh_vote == "YES") and (bk_vote == "YES") and (not wh_unreachable) and (not bk_unreachable)
    decision = "COMMIT" if both_yes else "ABORT"

    # Спочатку фіксуємо рішення у журналі tx_log і лише потім надсилаємо учасникам
    set_tx_decision(tx_id, decision)
    threading.Thread(target=send_decision_with_retry, args=(tx_id, decision), daemon=True).start()

    if decision == "COMMIT":
        upsert_order(order_id, req.user, req.product, req.qty, amount, "CONFIRMED")
        try:
            save_receipt_to_s3(order_id, req.user, req.product, req.qty, amount)
        except Exception:
            pass
        return {"order_id": order_id, "tx_id": tx_id, "status": "CONFIRMED"}

    upsert_order(order_id, req.user, req.product, req.qty, amount, "FAILED")
    if wh_unreachable or bk_unreachable:
        raise HTTPException(status_code=503, detail="service_unavailable")
    if wh_vote == "NO" and wh_reason == "out_of_stock":
        raise HTTPException(status_code=409, detail="out_of_stock")
    if bk_vote == "NO" and bk_reason == "insufficient_funds":
        raise HTTPException(status_code=402, detail="insufficient_funds")
    raise HTTPException(status_code=503, detail="service_unavailable")


@app.post("/orders", status_code=201)
def create_order(req: CreateOrderReq):
    """Приймає замовлення та виконує його за обраним режимом (Рівень 1 або 2PC)."""
    if USE_2PC:
        return process_order_2pc(req)
    return process_order_level1(req)
