"""Модуль для работы со статистикой бота (SQLite)."""

import datetime
import json
import logging
import sqlite3
import threading
from typing import Any

logger = logging.getLogger(__name__)

db_lock = threading.Lock()
DB_PATH = "bot_data.db"
_MSK_TZ = datetime.timezone(datetime.timedelta(hours=3))
_MAX_OCR_CACHE_ROWS = 5000


def _ensure_ocr_tables(conn: sqlite3.Connection) -> None:
    """Create OCR cache and daily usage tables if missing."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ocr_cache (
            cache_key TEXT PRIMARY KEY,
            codes_json TEXT NOT NULL,
            used_model TEXT NOT NULL,
            created_at TIMESTAMP NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ocr_daily_usage (
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, day)
        )
    """)

def init_db() -> None:
    """Инициализация базы данных."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    last_name TEXT,
                    last_seen TIMESTAMP,
                    request_count INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    action TEXT,
                    details TEXT,
                    file_id TEXT,
                    timestamp TIMESTAMP
                )
            """)
            try:
                conn.execute("ALTER TABLE activity ADD COLUMN details TEXT")
            except sqlite3.OperationalError:
                pass  # Колонка уже существует
            try:
                conn.execute("ALTER TABLE activity ADD COLUMN file_id TEXT")
            except sqlite3.OperationalError:
                pass
            _ensure_ocr_tables(conn)
            conn.commit()

def log_activity(user: Any, action: str, details: str = "", file_id: str | None = None) -> None:
    """Логирование действия пользователя."""
    tz_msk = datetime.timezone(datetime.timedelta(hours=3))
    now = datetime.datetime.now(tz_msk).isoformat()
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("""
                INSERT INTO users (user_id, username, first_name, last_name, last_seen, request_count)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username,
                    first_name=excluded.first_name,
                    last_name=excluded.last_name,
                    last_seen=excluded.last_seen,
                    request_count=request_count+1
            """, (user.id, user.username, user.first_name, user.last_name, now))
            
            conn.execute("""
                INSERT INTO activity (user_id, action, details, file_id, timestamp)
                VALUES (?, ?, ?, ?, ?)
            """, (user.id, action, details, file_id, now))
            conn.commit()

def get_stats() -> dict[str, int]:
    """Получение общей статистики."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            total_users = conn.execute("SELECT COUNT(*) as c FROM users").fetchone()["c"]
            
            tz_msk = datetime.timezone(datetime.timedelta(hours=3))
            today = datetime.datetime.now(tz_msk).strftime("%Y-%m-%d")
            
            today_users = conn.execute(
                "SELECT COUNT(DISTINCT user_id) as c FROM activity WHERE substr(timestamp, 1, 10) = ?",
                (today,)
            ).fetchone()["c"]
            total_requests = conn.execute("SELECT SUM(request_count) as c FROM users").fetchone()["c"] or 0
            
            return {
                "total_users": total_users,
                "today_users": today_users,
                "total_requests": total_requests
            }

def get_users(limit: int = 50, offset: int = 0) -> list[dict]:
    """Список пользователей."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM users ORDER BY last_seen DESC LIMIT ? OFFSET ?", 
                (limit, offset)
            ).fetchall()
            return [dict(row) for row in rows]

def get_user_activity(user_id: int, limit: int = 50) -> list[dict]:
    """Активность конкретного пользователя."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM activity WHERE user_id=? ORDER BY timestamp DESC LIMIT ?", 
                (user_id, limit)
            ).fetchall()
            return [dict(row) for row in rows]

def get_recent_activity(limit: int = 15) -> list[dict]:
    """Последняя активность всех пользователей."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT a.id, a.user_id, a.action, a.details, a.file_id, a.timestamp, u.username, u.first_name 
                FROM activity a 
                LEFT JOIN users u ON a.user_id = u.user_id 
                ORDER BY a.timestamp DESC LIMIT ?
            """, (limit,)).fetchall()
            return [dict(row) for row in rows]

def get_activity_by_id(act_id: int) -> dict | None:
    """Получить действие по ID."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM activity WHERE id=?", (act_id,)).fetchone()
            return dict(row) if row else None

def delete_last_activities(limit: int = 5) -> None:
    """Очистить последние N действий."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("""
                DELETE FROM activity 
                WHERE id IN (
                    SELECT id FROM activity ORDER BY timestamp DESC LIMIT ?
                )
            """, (limit,))
            conn.commit()


def get_all_user_ids() -> list[int]:
    """Получить все ID пользователей для рассылки."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute("SELECT user_id FROM users").fetchall()
            return [row[0] for row in rows]


def get_cached_ocr(cache_key: str) -> tuple[list[str], str] | None:
    """Return cached (codes, used_model) for an image hash/mode key, or None."""
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            _ensure_ocr_tables(conn)
            row = conn.execute(
                "SELECT codes_json, used_model FROM ocr_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            try:
                codes = json.loads(row[0])
            except json.JSONDecodeError:
                logger.warning("Corrupted OCR cache entry for key %s", cache_key)
                return None
            if not isinstance(codes, list):
                return None
            return [str(c) for c in codes], str(row[1])


def save_cached_ocr(cache_key: str, codes: list[str], used_model: str) -> None:
    """Persist OCR result in SQLite cache and prune oldest rows past cap."""
    now = datetime.datetime.now(_MSK_TZ).isoformat()
    payload = json.dumps(codes, ensure_ascii=False)
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            _ensure_ocr_tables(conn)
            conn.execute(
                """
                INSERT INTO ocr_cache (cache_key, codes_json, used_model, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    codes_json = excluded.codes_json,
                    used_model = excluded.used_model,
                    created_at = excluded.created_at
                """,
                (cache_key, payload, used_model, now),
            )
            conn.execute(
                """
                DELETE FROM ocr_cache
                WHERE cache_key IN (
                    SELECT cache_key FROM ocr_cache
                    ORDER BY created_at DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (_MAX_OCR_CACHE_ROWS,),
            )
            conn.commit()


def get_daily_ocr_count(user_id: int) -> int:
    """Return number of paid OCR API calls made by user today (MSK)."""
    today = datetime.datetime.now(_MSK_TZ).strftime("%Y-%m-%d")
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            _ensure_ocr_tables(conn)
            row = conn.execute(
                "SELECT count FROM ocr_daily_usage WHERE user_id = ? AND day = ?",
                (user_id, today),
            ).fetchone()
            return int(row[0]) if row else 0


def increment_daily_ocr_count(user_id: int, amount: int = 1) -> int:
    """Increment and return today's paid OCR API call count for user (MSK)."""
    if amount <= 0:
        return get_daily_ocr_count(user_id)
    today = datetime.datetime.now(_MSK_TZ).strftime("%Y-%m-%d")
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            _ensure_ocr_tables(conn)
            conn.execute(
                """
                INSERT INTO ocr_daily_usage (user_id, day, count)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, day) DO UPDATE SET
                    count = count + excluded.count
                """,
                (user_id, today, amount),
            )
            row = conn.execute(
                "SELECT count FROM ocr_daily_usage WHERE user_id = ? AND day = ?",
                (user_id, today),
            ).fetchone()
            conn.commit()
            return int(row[0]) if row else amount
