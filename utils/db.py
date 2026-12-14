"""Модуль для работы со статистикой бота (SQLite)."""

import datetime
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
from typing import Any

logger = logging.getLogger(__name__)

db_lock = threading.Lock()
# Overridable via DB_PATH env so the bot and the HTTP API share one file.
# Tests monkeypatch this module-level name, so _connect() must read it at call time.
DB_PATH = os.getenv("DB_PATH", "bot_data.db")
_PBKDF2_ITERATIONS = 200_000
_LINK_CODE_TTL_MINUTES = 10
_MAX_SERVER_EVENTS = 100
_MSK_TZ = datetime.timezone(datetime.timedelta(hours=3))
_MAX_OCR_CACHE_ROWS = 5000


def _connect() -> sqlite3.Connection:
    """Open a connection to the shared database.

    WAL + busy_timeout are needed because the Telegram bot threads and the
    FastAPI workers write to the same file concurrently; without them SQLite
    raises 'database is locked' under load.
    """
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_app_tables(conn: sqlite3.Connection) -> None:
    """Create tables and columns used by the mobile app API if missing."""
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
    for column_ddl in (
        "ALTER TABLE activity ADD COLUMN client_event_id TEXT",
        "ALTER TABLE activity ADD COLUMN source TEXT DEFAULT 'telegram'",
    ):
        try:
            conn.execute(column_ddl)
        except sqlite3.OperationalError:
            pass  # Column already exists
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_activity_client_event_id "
        "ON activity(client_event_id) WHERE client_event_id IS NOT NULL"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            telegram_user_id INTEGER UNIQUE,
            created_at TIMESTAMP NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_tokens (
            token TEXT PRIMARY KEY,
            account_id INTEGER NOT NULL,
            created_at TIMESTAMP NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS link_codes (
            code TEXT PRIMARY KEY,
            telegram_user_id INTEGER NOT NULL,
            expires_at TIMESTAMP NOT NULL
        )
    """)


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
        with _connect() as conn:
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
            _ensure_app_tables(conn)
            conn.commit()

def log_activity(user: Any, action: str, details: str = "", file_id: str | None = None) -> None:
    """Логирование действия пользователя."""
    tz_msk = datetime.timezone(datetime.timedelta(hours=3))
    now = datetime.datetime.now(tz_msk).isoformat()
    with db_lock:
        with _connect() as conn:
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
        with _connect() as conn:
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
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM users ORDER BY last_seen DESC LIMIT ? OFFSET ?", 
                (limit, offset)
            ).fetchall()
            return [dict(row) for row in rows]

def get_user_activity(user_id: int, limit: int = 50) -> list[dict]:
    """Активность конкретного пользователя."""
    with db_lock:
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM activity WHERE user_id=? ORDER BY timestamp DESC LIMIT ?", 
                (user_id, limit)
            ).fetchall()
            return [dict(row) for row in rows]

def get_recent_activity(limit: int = 15) -> list[dict]:
    """Последняя активность всех пользователей."""
    with db_lock:
        with _connect() as conn:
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
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM activity WHERE id=?", (act_id,)).fetchone()
            return dict(row) if row else None

def delete_last_activities(limit: int = 5) -> None:
    """Очистить последние N действий."""
    with db_lock:
        with _connect() as conn:
            conn.execute("""
                DELETE FROM activity 
                WHERE id IN (
                    SELECT id FROM activity ORDER BY timestamp DESC LIMIT ?
                )
            """, (limit,))
            conn.commit()


def get_all_user_ids() -> list[int]:
    """Получить все ID пользователей для рассылки (исключая мобильные устройства)."""
    with db_lock:
        with _connect() as conn:
            rows = conn.execute("SELECT user_id FROM users WHERE user_id > 0").fetchall()
            return [row[0] for row in rows]


def get_cached_ocr(cache_key: str) -> tuple[list[str], str] | None:
    """Return cached (codes, used_model) for an image hash/mode key, or None."""
    with db_lock:
        with _connect() as conn:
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
        with _connect() as conn:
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
        with _connect() as conn:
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
        with _connect() as conn:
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


# ---------------------------------------------------------------------------
# Mobile app accounts, tokens and sync
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.datetime.now(_MSK_TZ).isoformat()


def _hash_password(password: str, salt_hex: str) -> str:
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), _PBKDF2_ITERATIONS
    )
    return digest.hex()


def _make_password_record(password: str) -> str:
    """Return 'salt$hash' so the salt travels with the hash."""
    salt_hex = secrets.token_hex(16)
    return f"{salt_hex}${_hash_password(password, salt_hex)}"


def _verify_password(password: str, record: str) -> bool:
    try:
        salt_hex, expected = record.split("$", 1)
    except ValueError:
        return False
    actual = _hash_password(password, salt_hex)
    return hmac.compare_digest(actual, expected)


def _issue_token(conn: sqlite3.Connection, account_id: int) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO app_tokens (token, account_id, created_at) VALUES (?, ?, ?)",
        (token, account_id, _now_iso()),
    )
    return token


def _account_dict(row: sqlite3.Row) -> dict[str, Any]:
    telegram_user_id = row["telegram_user_id"]
    account_id = int(row["id"])
    username = str(row["username"])
    display_name = f"Приложение #{account_id}" if username.startswith("guest_") else username
    return {
        "id": account_id,
        "username": username,
        "display_name": display_name,
        "telegram_user_id": telegram_user_id,
        # Mobile-only accounts get a negative synthetic id so they never collide
        # with real (positive) Telegram user ids in the shared users/activity tables.
        "effective_user_id": int(telegram_user_id) if telegram_user_id is not None else -account_id,
    }


def _ensure_user_row(
    conn: sqlite3.Connection,
    user_id: int,
    username: str | None,
    first_name: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO users (user_id, username, first_name, last_name, last_seen, request_count)
        VALUES (?, ?, ?, NULL, ?, 0)
        ON CONFLICT(user_id) DO NOTHING
        """,
        (user_id, username, first_name or username, _now_iso()),
    )


def register_app_account(username: str, password: str) -> dict[str, Any]:
    """Create a mobile account and return {'token': str, 'account': dict}.

    Raises ValueError('username_taken') when the username already exists.
    """
    with db_lock:
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            _ensure_app_tables(conn)
            try:
                cursor = conn.execute(
                    "INSERT INTO app_accounts (username, password_hash, created_at) VALUES (?, ?, ?)",
                    (username, _make_password_record(password), _now_iso()),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("username_taken") from exc
            account_id = int(cursor.lastrowid)
            _ensure_user_row(conn, -account_id, username)
            token = _issue_token(conn, account_id)
            row = conn.execute("SELECT * FROM app_accounts WHERE id = ?", (account_id,)).fetchone()
            conn.commit()
            return {"token": token, "account": _account_dict(row)}


def authenticate_app_account(username: str, password: str) -> dict[str, Any] | None:
    """Verify credentials; return {'token', 'account'} or None."""
    with db_lock:
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            _ensure_app_tables(conn)
            row = conn.execute(
                "SELECT * FROM app_accounts WHERE username = ?", (username,)
            ).fetchone()
            if row is None or not _verify_password(password, row["password_hash"]):
                return None
            token = _issue_token(conn, int(row["id"]))
            conn.commit()
            return {"token": token, "account": _account_dict(row)}


def get_account_by_token(token: str) -> dict[str, Any] | None:
    """Resolve a bearer token to its account dict, or None."""
    with db_lock:
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            _ensure_app_tables(conn)
            row = conn.execute(
                """
                SELECT a.* FROM app_accounts a
                JOIN app_tokens t ON t.account_id = a.id
                WHERE t.token = ?
                """,
                (token,),
            ).fetchone()
            return _account_dict(row) if row else None


def get_or_create_guest_account(device_id: str) -> dict[str, Any]:
    """Return a persistent guest account tied to a device ID (no password login)."""
    username = f"guest_{device_id[:24]}"
    with db_lock:
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            _ensure_app_tables(conn)
            row = conn.execute(
                "SELECT * FROM app_accounts WHERE username = ?", (username,)
            ).fetchone()
            if row is None:
                # Empty password_hash fails _verify_password split("$", 1), blocking password login.
                cursor = conn.execute(
                    "INSERT INTO app_accounts (username, password_hash, created_at) VALUES (?, '', ?)",
                    (username, _now_iso()),
                )
                account_id = int(cursor.lastrowid)
                row = conn.execute(
                    "SELECT * FROM app_accounts WHERE id = ?", (account_id,)
                ).fetchone()
            else:
                account_id = int(row["id"])
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, last_name, last_seen, request_count)
                VALUES (?, ?, ?, NULL, ?, 0)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name
                """,
                (-account_id, f"app_{account_id}", f"Приложение #{account_id}", _now_iso()),
            )
            conn.commit()
            return _account_dict(row)


def create_telegram_link_code(telegram_user_id: int) -> str:
    """Create a one-time 6-digit code (valid 10 minutes) for linking an app account."""
    now = datetime.datetime.now(_MSK_TZ)
    expires_at = (now + datetime.timedelta(minutes=_LINK_CODE_TTL_MINUTES)).isoformat()
    with db_lock:
        with _connect() as conn:
            _ensure_app_tables(conn)
            conn.execute("DELETE FROM link_codes WHERE expires_at < ?", (now.isoformat(),))
            conn.execute(
                "DELETE FROM link_codes WHERE telegram_user_id = ?", (telegram_user_id,)
            )
            code = f"{secrets.randbelow(1_000_000):06d}"
            while conn.execute("SELECT 1 FROM link_codes WHERE code = ?", (code,)).fetchone():
                code = f"{secrets.randbelow(1_000_000):06d}"
            conn.execute(
                "INSERT INTO link_codes (code, telegram_user_id, expires_at) VALUES (?, ?, ?)",
                (code, telegram_user_id, expires_at),
            )
            conn.commit()
            return code


def link_account_to_telegram(account_id: int, code: str) -> int | None:
    """Attach the Telegram id behind `code` to the account; return it or None if invalid."""
    now_iso = _now_iso()
    with db_lock:
        with _connect() as conn:
            _ensure_app_tables(conn)
            row = conn.execute(
                "SELECT telegram_user_id FROM link_codes WHERE code = ? AND expires_at >= ?",
                (code, now_iso),
            ).fetchone()
            if row is None:
                return None
            telegram_user_id = int(row[0])
            taken = conn.execute(
                "SELECT id FROM app_accounts WHERE telegram_user_id = ? AND id != ?",
                (telegram_user_id, account_id),
            ).fetchone()
            if taken is not None:
                return None
            conn.execute(
                "UPDATE app_accounts SET telegram_user_id = ? WHERE id = ?",
                (telegram_user_id, account_id),
            )
            # Move history recorded under the synthetic id to the real Telegram id.
            conn.execute(
                "UPDATE activity SET user_id = ? WHERE user_id = ?",
                (telegram_user_id, -account_id),
            )
            _ensure_user_row(conn, telegram_user_id, None)
            conn.execute("DELETE FROM link_codes WHERE code = ?", (code,))
            conn.commit()
            return telegram_user_id


def _insert_app_event(
    conn: sqlite3.Connection,
    user_id: int,
    action: str,
    details: str,
    timestamp: str,
    client_event_id: str | None,
    source: str,
) -> bool:
    """Insert one activity row; returns True when a new row was created."""
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO activity
            (user_id, action, details, file_id, timestamp, client_event_id, source)
        VALUES (?, ?, ?, NULL, ?, ?, ?)
        """,
        (user_id, action, details, timestamp, client_event_id, source),
    )
    if cursor.rowcount > 0:
        return True
    if client_event_id:
        conn.execute(
            """
            UPDATE activity
               SET action = ?, details = ?
             WHERE client_event_id = ?
               AND length(?) > length(COALESCE(details, ''))
            """,
            (action, details, client_event_id, details),
        )
    return False


def sync_app_events(
    account: dict[str, Any],
    events: list[dict[str, Any]],
    since: str | None = None,
) -> dict[str, Any]:
    """Store events from the app (idempotent by client_event_id) and return server history."""
    user_id = int(account["effective_user_id"])
    now_iso = _now_iso()
    synced_ids: list[str] = []
    with db_lock:
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            _ensure_app_tables(conn)
            _ensure_user_row(conn, user_id, account.get("username"))
            inserted = 0
            for event in events:
                client_event_id = str(event["client_event_id"])
                created = _insert_app_event(
                    conn,
                    user_id,
                    str(event.get("action", "")),
                    str(event.get("details", "")),
                    str(event.get("timestamp") or now_iso),
                    client_event_id,
                    str(event.get("source") or "android"),
                )
                if created:
                    inserted += 1
                synced_ids.append(client_event_id)
            if inserted:
                conn.execute(
                    "UPDATE users SET last_seen = ?, request_count = request_count + ? WHERE user_id = ?",
                    (now_iso, inserted, user_id),
                )

            query = (
                "SELECT id, action, details, timestamp, client_event_id, source "
                "FROM activity WHERE user_id = ?"
            )
            params: list[Any] = [user_id]
            if since:
                query += " AND timestamp > ?"
                params.append(since)
            query += " ORDER BY timestamp DESC LIMIT ?"
            params.append(_MAX_SERVER_EVENTS)
            server_events = [dict(row) for row in conn.execute(query, params).fetchall()]
            conn.commit()
    return {"synced_ids": synced_ids, "server_events": server_events, "server_time": now_iso}


def log_app_activity(
    account: dict[str, Any],
    action: str,
    details: str = "",
    client_event_id: str | None = None,
    source: str = "mobile",
) -> None:
    """Record a server-side action (e.g. OCR) performed on behalf of an app account."""
    user_id = int(account["effective_user_id"])
    now_iso = _now_iso()
    with db_lock:
        with _connect() as conn:
            _ensure_app_tables(conn)
            _ensure_user_row(conn, user_id, account.get("username"))
            created = _insert_app_event(
                conn, user_id, action, details, now_iso, client_event_id, source
            )
            if created:
                conn.execute(
                    "UPDATE users SET last_seen = ?, request_count = request_count + 1 WHERE user_id = ?",
                    (now_iso, user_id),
                )
            conn.commit()
