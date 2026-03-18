import json
import time
from contextlib import contextmanager
from typing import Any

import pymysql
from pymysql.cursors import DictCursor

from config import settings

ALLOWED_STATUSES = {"draft", "new", "submitted", "in_work", "done", "canceled"}
DELIVERY_RETRYABLE_STATUSES = {"pending", "retry", "in_progress"}


class DatabaseError(Exception):
    pass


def get_connection(retries: int = 20, delay: float = 1.5):
    last_error: Exception | None = None
    for _ in range(retries):
        try:
            return pymysql.connect(
                host=settings.mysql_host,
                port=int(settings.mysql_port),
                user=settings.mysql_user,
                password=settings.mysql_password,
                database=settings.mysql_db,
                charset="utf8mb4",
                cursorclass=DictCursor,
                autocommit=False,
            )
        except Exception as exc:
            last_error = exc
            time.sleep(delay)
    raise DatabaseError(f"Cannot connect to DB: {last_error}")


@contextmanager
def db_cursor():
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            yield conn, cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db_if_needed() -> None:
    with db_cursor() as (_, cur):
        cur.execute("SELECT 1")
    run_migrations()


def _column_exists(cur, table_name: str, column_name: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s
        LIMIT 1
        """,
        (table_name, column_name),
    )
    return cur.fetchone() is not None


def _index_exists(cur, table_name: str, index_name: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.statistics
        WHERE table_schema = DATABASE() AND table_name = %s AND index_name = %s
        LIMIT 1
        """,
        (table_name, index_name),
    )
    return cur.fetchone() is not None


def _add_column_if_missing(cur, table_name: str, column_name: str, definition_sql: str) -> None:
    if _column_exists(cur, table_name, column_name):
        return
    cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition_sql}")


def run_migrations() -> None:
    with db_cursor() as (_, cur):
        # Orders delivery columns
        for table_name, column_name, definition_sql in [
            ("orders", "telegram_delivery_status", "VARCHAR(32) NOT NULL DEFAULT 'pending' AFTER order_payload"),
            ("orders", "telegram_text_sent", "TINYINT(1) NOT NULL DEFAULT 0 AFTER telegram_delivery_status"),
            ("orders", "telegram_files_total", "INT NOT NULL DEFAULT 0 AFTER telegram_text_sent"),
            ("orders", "telegram_files_sent", "INT NOT NULL DEFAULT 0 AFTER telegram_files_total"),
            ("orders", "telegram_delivery_attempts", "INT NOT NULL DEFAULT 0 AFTER telegram_files_sent"),
            ("orders", "telegram_last_attempt_at", "DATETIME NULL AFTER telegram_delivery_attempts"),
            ("orders", "telegram_next_attempt_at", "DATETIME NULL AFTER telegram_last_attempt_at"),
            ("orders", "telegram_last_error", "TEXT NULL AFTER telegram_next_attempt_at"),
            ("orders", "telegram_delivered_at", "DATETIME NULL AFTER telegram_last_error"),
            ("orders", "telegram_chat_id_used", "VARCHAR(255) NULL AFTER telegram_delivered_at"),
            ("orders", "telegram_summary_message_id", "BIGINT NULL AFTER telegram_chat_id_used"),
            ("order_files", "file_name", "VARCHAR(255) NULL"),
            ("order_files", "file_type", "VARCHAR(255) NULL"),
        ]:
            _add_column_if_missing(cur, table_name, column_name, definition_sql)

        if not _index_exists(cur, "orders", "idx_orders_tg_delivery"):
            cur.execute(
                "ALTER TABLE orders ADD KEY idx_orders_tg_delivery (telegram_delivery_status, telegram_next_attempt_at)"
            )

        # Keep legacy/new order_files columns aligned
        cur.execute(
            """
            UPDATE order_files
            SET file_name = COALESCE(file_name, original_name),
                file_type = COALESCE(file_type, mime_type)
            WHERE file_name IS NULL OR file_type IS NULL
            """
        )

        # Per-file delivery table
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS order_file_delivery (
              id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
              order_id BIGINT UNSIGNED NOT NULL,
              order_file_id BIGINT UNSIGNED NOT NULL,
              telegram_sent TINYINT(1) NOT NULL DEFAULT 0,
              telegram_message_id BIGINT NULL,
              delivery_attempts INT NOT NULL DEFAULT 0,
              last_attempt_at DATETIME NULL,
              next_attempt_at DATETIME NULL,
              last_error TEXT NULL,
              delivered_at DATETIME NULL,
              created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
              updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
              PRIMARY KEY (id),
              UNIQUE KEY uniq_order_file_delivery_file (order_file_id),
              KEY idx_order_file_delivery_order (order_id, telegram_sent, next_attempt_at),
              CONSTRAINT fk_order_file_delivery_order FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
              CONSTRAINT fk_order_file_delivery_file FOREIGN KEY (order_file_id) REFERENCES order_files(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )

        cur.execute(
            """
            INSERT INTO order_file_delivery (order_id, order_file_id, telegram_sent, next_attempt_at)
            SELECT ofi.order_id, ofi.id, 0, NOW()
            FROM order_files ofi
            LEFT JOIN order_file_delivery ofd ON ofd.order_file_id = ofi.id
            WHERE ofd.id IS NULL
            """
        )


# -----------------------------
# Bot config (table: bot_config)
# -----------------------------
def get_bot_config() -> dict[str, str]:
    with db_cursor() as (_, cur):
        cur.execute("SELECT config_key, config_value FROM bot_config")
        rows = cur.fetchall()
        cfg: dict[str, str] = {}
        for r in rows:
            k = str(r.get("config_key", ""))
            v = r.get("config_value")
            cfg[k] = "" if v is None else str(v)
        return cfg


def set_bot_config(key: str, value: str) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            INSERT INTO bot_config (config_key, config_value)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE config_value=VALUES(config_value), updated_at=NOW()
            ''',
            (key, value),
        )


def set_bot_config_many(items: dict[str, str]) -> None:
    if not items:
        return
    with db_cursor() as (_, cur):
        cur.executemany(
            '''
            INSERT INTO bot_config (config_key, config_value)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE config_value=VALUES(config_value), updated_at=NOW()
            ''',
            [(str(k), "" if v is None else str(v)) for k, v in items.items()],
        )


# -----------------------------
# Orders + chat (tables: orders, order_messages, order_files)
# -----------------------------
def create_order(user_id: int, username: str | None, full_name: str | None, branch: str) -> int:
    payload = {"branch": branch}
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            INSERT INTO orders (user_id, username, full_name, branch, status, order_payload, updated_at)
            VALUES (%s, %s, %s, %s, 'draft', %s, NOW())
            ''',
            (user_id, username, full_name, branch, json.dumps(payload, ensure_ascii=False)),
        )
        return int(cur.lastrowid)


def get_last_user_order(user_id: int) -> dict[str, Any] | None:
    with db_cursor() as (_, cur):
        cur.execute(
            "SELECT * FROM orders WHERE user_id=%s ORDER BY updated_at DESC, created_at DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def find_or_create_active_order(user_id: int, username: str | None, full_name: str | None) -> int:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            SELECT id FROM orders
            WHERE user_id=%s AND status IN ('draft','new','submitted','in_work')
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1
            ''',
            (user_id,),
        )
        row = cur.fetchone()
        if row:
            return int(row["id"])

        cur.execute(
            '''
            INSERT INTO orders (user_id, username, full_name, branch, status, order_payload, updated_at)
            VALUES (%s, %s, %s, 'dialog', 'new', %s, NOW())
            ''',
            (user_id, username, full_name, json.dumps({"branch": "dialog"}, ensure_ascii=False)),
        )
        return int(cur.lastrowid)


def update_order_contact(order_id: int, username: str | None, full_name: str | None) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            "UPDATE orders SET username=%s, full_name=%s, updated_at=NOW() WHERE id=%s",
            (username, full_name, order_id),
        )


def update_order_payload(order_id: int, payload: dict[str, Any], summary: str | None = None) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            UPDATE orders
            SET order_payload=%s, summary=%s, updated_at=NOW()
            WHERE id=%s
            ''',
            (json.dumps(payload, ensure_ascii=False), summary, order_id),
        )


def finalize_order(order_id: int, summary: str | None = None) -> None:
    with db_cursor() as (_, cur):
        cur.execute("SELECT status FROM orders WHERE id=%s", (order_id,))
        row = cur.fetchone()
        if not row:
            return
        status = (row.get("status") or "draft")
        new_status = "new" if status in ("draft", "", None) else str(status)
        if new_status not in ALLOWED_STATUSES:
            new_status = "new"
        cur.execute(
            "UPDATE orders SET status=%s, summary=%s, updated_at=NOW() WHERE id=%s",
            (new_status, summary, order_id),
        )


def enqueue_order_telegram_delivery(order_id: int, chat_id_used: str | None = None) -> None:
    with db_cursor() as (_, cur):
        cur.execute("SELECT COUNT(*) AS c FROM order_files WHERE order_id=%s", (order_id,))
        files_total = int((cur.fetchone() or {}).get("c", 0))
        cur.execute(
            '''
            UPDATE orders
            SET telegram_delivery_status='pending',
                telegram_files_total=%s,
                telegram_files_sent=COALESCE(telegram_files_sent, 0),
                telegram_next_attempt_at=NOW(),
                telegram_last_error=NULL,
                telegram_chat_id_used=%s,
                telegram_delivered_at=NULL,
                updated_at=NOW()
            WHERE id=%s
            ''',
            (files_total, chat_id_used, order_id),
        )

        cur.execute(
            '''
            INSERT INTO order_file_delivery (order_id, order_file_id, telegram_sent, next_attempt_at)
            SELECT ofi.order_id, ofi.id, 0, NOW()
            FROM order_files ofi
            LEFT JOIN order_file_delivery ofd ON ofd.order_file_id = ofi.id
            WHERE ofi.order_id=%s AND ofd.id IS NULL
            ''',
            (order_id,),
        )


def mark_order_delivery_attempt(order_id: int, chat_id_used: str | None = None) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            UPDATE orders
            SET telegram_delivery_attempts=telegram_delivery_attempts+1,
                telegram_last_attempt_at=NOW(),
                telegram_delivery_status='in_progress',
                telegram_chat_id_used=COALESCE(%s, telegram_chat_id_used),
                updated_at=NOW()
            WHERE id=%s
            ''',
            (chat_id_used, order_id),
        )


def mark_order_delivery_text_sent(order_id: int, message_id: int | None, chat_id_used: str | None = None) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            UPDATE orders
            SET telegram_text_sent=1,
                telegram_summary_message_id=COALESCE(%s, telegram_summary_message_id),
                telegram_last_error=NULL,
                telegram_chat_id_used=COALESCE(%s, telegram_chat_id_used),
                updated_at=NOW()
            WHERE id=%s
            ''',
            (message_id, chat_id_used, order_id),
        )


def mark_order_file_delivery_attempt(order_file_id: int) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            UPDATE order_file_delivery
            SET delivery_attempts=delivery_attempts+1,
                last_attempt_at=NOW(),
                updated_at=NOW()
            WHERE order_file_id=%s
            ''',
            (order_file_id,),
        )


def mark_order_file_delivered(order_file_id: int, message_id: int | None) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            UPDATE order_file_delivery
            SET telegram_sent=1,
                telegram_message_id=%s,
                next_attempt_at=NULL,
                last_error=NULL,
                delivered_at=NOW(),
                updated_at=NOW()
            WHERE order_file_id=%s
            ''',
            (message_id, order_file_id),
        )


def set_order_file_delivery_error(order_file_id: int, error: str, next_attempt_seconds: int) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            UPDATE order_file_delivery
            SET telegram_sent=0,
                last_error=%s,
                next_attempt_at=DATE_ADD(NOW(), INTERVAL %s SECOND),
                updated_at=NOW()
            WHERE order_file_id=%s
            ''',
            (error[:2000], next_attempt_seconds, order_file_id),
        )


def set_order_delivery_error(
    order_id: int,
    status: str,
    error: str,
    next_attempt_seconds: int | None,
    chat_id_used: str | None = None,
) -> None:
    with db_cursor() as (_, cur):
        if next_attempt_seconds is None:
            cur.execute(
                '''
                UPDATE orders
                SET telegram_delivery_status=%s,
                    telegram_last_error=%s,
                    telegram_next_attempt_at=NULL,
                    telegram_chat_id_used=COALESCE(%s, telegram_chat_id_used),
                    updated_at=NOW()
                WHERE id=%s
                ''',
                (status, error[:2000], chat_id_used, order_id),
            )
        else:
            cur.execute(
                '''
                UPDATE orders
                SET telegram_delivery_status=%s,
                    telegram_last_error=%s,
                    telegram_next_attempt_at=DATE_ADD(NOW(), INTERVAL %s SECOND),
                    telegram_chat_id_used=COALESCE(%s, telegram_chat_id_used),
                    updated_at=NOW()
                WHERE id=%s
                ''',
                (status, error[:2000], next_attempt_seconds, chat_id_used, order_id),
            )


def mark_order_delivery_completed(order_id: int, chat_id_used: str | None = None) -> None:
    with db_cursor() as (_, cur):
        cur.execute(
            "SELECT COUNT(*) AS c FROM order_files WHERE order_id=%s",
            (order_id,),
        )
        total = int((cur.fetchone() or {}).get("c", 0))
        cur.execute(
            "SELECT COUNT(*) AS c FROM order_file_delivery WHERE order_id=%s AND telegram_sent=1",
            (order_id,),
        )
        sent = int((cur.fetchone() or {}).get("c", 0))
        cur.execute(
            '''
            UPDATE orders
            SET telegram_delivery_status='delivered',
                telegram_files_total=%s,
                telegram_files_sent=%s,
                telegram_next_attempt_at=NULL,
                telegram_last_error=NULL,
                telegram_delivered_at=NOW(),
                telegram_chat_id_used=COALESCE(%s, telegram_chat_id_used),
                updated_at=NOW()
            WHERE id=%s
            ''',
            (total, sent, chat_id_used, order_id),
        )


def refresh_order_delivery_counters(order_id: int) -> None:
    with db_cursor() as (_, cur):
        cur.execute("SELECT COUNT(*) AS c FROM order_files WHERE order_id=%s", (order_id,))
        total = int((cur.fetchone() or {}).get("c", 0))
        cur.execute("SELECT COUNT(*) AS c FROM order_file_delivery WHERE order_id=%s AND telegram_sent=1", (order_id,))
        sent = int((cur.fetchone() or {}).get("c", 0))
        cur.execute(
            "UPDATE orders SET telegram_files_total=%s, telegram_files_sent=%s, updated_at=NOW() WHERE id=%s",
            (total, sent, order_id),
        )


def get_pending_telegram_orders(limit: int = 20) -> list[dict[str, Any]]:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            SELECT *
            FROM orders
            WHERE telegram_delivery_status IN ('pending','retry','in_progress')
              AND (telegram_next_attempt_at IS NULL OR telegram_next_attempt_at <= NOW())
            ORDER BY COALESCE(telegram_next_attempt_at, created_at) ASC, id ASC
            LIMIT %s
            ''',
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]


def get_order_delivery_files(order_id: int) -> list[dict[str, Any]]:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            SELECT
                ofi.id,
                ofi.order_id,
                ofi.telegram_file_id,
                COALESCE(ofi.file_name, ofi.original_name) AS file_name,
                COALESCE(ofi.file_type, ofi.mime_type) AS file_type,
                ofd.telegram_sent,
                ofd.telegram_message_id,
                ofd.delivery_attempts,
                ofd.last_attempt_at,
                ofd.next_attempt_at,
                ofd.last_error,
                ofd.delivered_at
            FROM order_files ofi
            LEFT JOIN order_file_delivery ofd ON ofd.order_file_id = ofi.id
            WHERE ofi.order_id=%s
            ORDER BY ofi.created_at ASC
            ''',
            (order_id,),
        )
        return [dict(r) for r in cur.fetchall()]


def list_orders(status: str | None = None, limit: int = 200, offset: int = 0) -> list[dict[str, Any]]:
    with db_cursor() as (_, cur):
        if status:
            cur.execute(
                "SELECT * FROM orders WHERE status=%s ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (status, limit, offset),
            )
        else:
            cur.execute(
                "SELECT * FROM orders ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (limit, offset),
            )
        return [dict(r) for r in cur.fetchall()]


def get_orders_paginated(limit: int, offset: int, status_filter: str | None = None) -> list[dict[str, Any]]:
    return list_orders(status_filter, limit=limit, offset=offset)


def get_order_statistics() -> dict[str, int]:
    with db_cursor() as (_, cur):
        cur.execute("SELECT COUNT(*) AS c FROM orders")
        total = int(cur.fetchone()["c"])
        cur.execute("SELECT COUNT(*) AS c FROM orders WHERE status IN ('new','submitted')")
        new_orders = int(cur.fetchone()["c"])
        cur.execute("SELECT COUNT(*) AS c FROM orders WHERE status IN ('new','submitted','in_work','draft')")
        active_orders = int(cur.fetchone()["c"])
    return {"total_orders": total, "new_orders": new_orders, "active_orders": active_orders}


def get_order(order_id: int) -> dict[str, Any] | None:
    with db_cursor() as (_, cur):
        cur.execute("SELECT * FROM orders WHERE id=%s", (order_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def update_order_status(order_id: int, status: str) -> None:
    if status not in ALLOWED_STATUSES:
        raise ValueError("invalid status")
    with db_cursor() as (_, cur):
        cur.execute("UPDATE orders SET status=%s, updated_at=NOW() WHERE id=%s", (status, order_id))


def add_order_message(order_id: int, direction: str, text: str) -> None:
    with db_cursor() as (_, cur):
        try:
            cur.execute(
                '''
                INSERT INTO order_messages (order_id, direction, message_text, created_at)
                VALUES (%s, %s, %s, NOW())
                ''',
                (order_id, direction, text),
            )
        except Exception:
            cur.execute(
                '''
                INSERT INTO order_messages (order_id, direction, text, created_at)
                VALUES (%s, %s, %s, NOW())
                ''',
                (order_id, direction, text),
            )


def list_order_messages(order_id: int, limit: int = 30) -> list[dict[str, Any]]:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            SELECT * FROM order_messages
            WHERE order_id=%s
            ORDER BY created_at DESC
            LIMIT %s
            ''',
            (order_id, limit),
        )
        rows = cur.fetchall()
        return [dict(r) for r in reversed(rows)]


def add_order_file(
    order_id: int,
    telegram_file_id: str,
    file_unique_id: str | None,
    file_name: str | None,
    file_type: str | None,
) -> None:
    with db_cursor() as (_, cur):
        try:
            cur.execute(
                '''
                INSERT INTO order_files (order_id, telegram_file_id, file_unique_id, file_name, file_type, created_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ''',
                (order_id, telegram_file_id, file_unique_id, file_name, file_type),
            )
        except Exception:
            cur.execute(
                '''
                INSERT INTO order_files (order_id, telegram_file_id, original_name, mime_type, created_at)
                VALUES (%s, %s, %s, %s, NOW())
                ''',
                (order_id, telegram_file_id, file_name, file_type),
            )
        cur.execute(
            """
            INSERT INTO order_file_delivery (order_id, order_file_id, telegram_sent, next_attempt_at)
            SELECT %s, LAST_INSERT_ID(), 0, NOW()
            ON DUPLICATE KEY UPDATE updated_at=NOW()
            """,
            (order_id,),
        )


def list_order_files(order_id: int) -> list[dict[str, Any]]:
    with db_cursor() as (_, cur):
        cur.execute(
            '''
            SELECT
                id,
                order_id,
                telegram_file_id,
                file_unique_id,
                COALESCE(file_name, original_name) AS file_name,
                COALESCE(file_type, mime_type) AS file_type,
                created_at,
                COALESCE(file_name, original_name) AS original_name,
                COALESCE(file_type, mime_type) AS mime_type
            FROM order_files
            WHERE order_id=%s
            ORDER BY created_at DESC
            ''',
            (order_id,),
        )
        return [dict(r) for r in cur.fetchall()]
