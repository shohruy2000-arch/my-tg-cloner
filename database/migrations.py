"""Idempotent schema upgrade for PIN hashes and order status (SQLite/PostgreSQL)."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import inspect, text
from core.pin_auth import hash_pin


# Таблицы, которые раньше были общими для всех пользователей (этап 1: владелец у каждой записи).
OWNED_TABLES = ("article_items", "order_bot_configs", "parsed_posts", "miniapp_posts")


def backup_sqlite_before_upgrade(database: str | None) -> Path | None:
    if not database or database == ":memory:":
        return None
    source = Path(database).resolve()
    if not source.is_file():
        return None
    with closing(sqlite3.connect(str(source))) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        needs_upgrade = any(
            table in tables and column not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for table, column in (("users", "pin_hash"), ("orders", "status"), *((t, "user_id") for t in OWNED_TABLES))
        )
        if not needs_upgrade:
            return None
        folder = source.parent / "backups"
        folder.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = folder / f"{source.stem}-before-auth-orders-{stamp}-{uuid4().hex[:8]}.db"
        with closing(sqlite3.connect(str(target))) as destination:
            connection.backup(destination)
        return target


def upgrade_auth_orders(connection):
    """Run inside a transaction; errors must stop startup instead of being ignored."""
    inspector = inspect(connection)
    user_columns = {column["name"] for column in inspector.get_columns("users")}
    order_columns = {column["name"] for column in inspector.get_columns("orders")}
    if "pin_hash" not in user_columns:
        connection.execute(text("ALTER TABLE users ADD COLUMN pin_hash TEXT"))
    if "status" not in order_columns:
        connection.execute(text("ALTER TABLE orders ADD COLUMN status VARCHAR(50) NOT NULL DEFAULT 'new'"))
    connection.execute(text("UPDATE orders SET status = 'new' WHERE status IS NULL OR status = ''"))
    if "pin_code" in user_columns:
        rows = connection.execute(text("SELECT id, pin_code, pin_hash FROM users WHERE pin_code IS NOT NULL")).all()
        for user_id, legacy_pin, stored_hash in rows:
            # The shared default is deliberately disabled. Personal legacy PINs keep working.
            migrated = stored_hash or (hash_pin(legacy_pin) if legacy_pin and legacy_pin != "1234" else None)
            connection.execute(
                text("UPDATE users SET pin_hash = :pin_hash, pin_code = NULL WHERE id = :id"),
                {"id": user_id, "pin_hash": migrated},
            )


def upgrade_ownership(connection):
    """Добавляет user_id в бывшие общие таблицы и отдаёт старые записи единственному админу.

    Если админов не ровно один, старые записи остаются без владельца (NULL) —
    их не видит никто, пока админ не назначит владельца вручную. Это безопаснее,
    чем угадывать.
    """
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    for table in OWNED_TABLES:
        if table not in tables:
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "user_id" not in columns:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN user_id VARCHAR(36) REFERENCES users(id) ON DELETE CASCADE"))
            connection.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_user_id ON {table} (user_id)"))
    admins = connection.execute(text("SELECT id FROM users WHERE is_admin = :yes"), {"yes": True}).all()
    if len(admins) != 1:
        return
    for table in OWNED_TABLES:
        if table in tables:
            connection.execute(text(f"UPDATE {table} SET user_id = :owner WHERE user_id IS NULL"), {"owner": admins[0][0]})
