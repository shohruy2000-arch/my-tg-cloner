r"""Schema drift guard: every model column must reach old databases through init_db.

Run: .venv\Scripts\python.exe -m unittest test_schema_migrations -v

If test_models_match_snapshot fails, you changed a model. Add the column to an upgrade in
database/migrations.py (or the ALTER list in database/session.py), add it to MIGRATED_COLUMNS
below, then regenerate database/schema_snapshot.json.
"""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

_temporary = tempfile.TemporaryDirectory(prefix="clonner-schema-")
_database = Path(_temporary.name) / "schema.db"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///" + _database.as_posix()
os.environ.setdefault("JWT_SECRET_KEY", "offline-regression-key-not-for-production")

from database.models import Base
from database import session as session_module

ROOT = Path(__file__).parent

# Columns that existing databases receive only through migrations (not through create_all).
MIGRATED_COLUMNS = {
    "orders": ["foot_size_cm", "height_weight", "supplier_message", "status", "created_at", "updated_at"],
    "article_items": ["product_type", "user_id"],
    "projects": ["vton_enabled"],
    "users": ["pin_code", "pin_hash"],
    "order_bot_configs": ["user_id"],
    "parsed_posts": ["user_id"],
    "miniapp_posts": ["user_id"],
}


def _model_columns():
    return {t.name: sorted(c.name for c in t.columns) for t in Base.metadata.sorted_tables}


class SchemaMigrationTests(unittest.TestCase):
    def test_models_match_snapshot(self):
        snapshot = json.loads((ROOT / "database" / "schema_snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(_model_columns(), snapshot,
                         "Модель изменилась: добавьте миграцию и обновите database/schema_snapshot.json")

    def test_old_database_is_upgraded_to_model_schema(self):
        async def build_fresh():
            async with session_module.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            await session_module.engine.dispose()

        async def upgrade():
            await session_module.init_db()
            await session_module.engine.dispose()

        asyncio.run(build_fresh())
        # Simulate an old database: remove every column that only migrations add.
        con = sqlite3.connect(_database)
        con.execute("PRAGMA foreign_keys=OFF")
        for table, columns in MIGRATED_COLUMNS.items():
            # SQLite cannot DROP a column used in a foreign key, so rebuild the table without them.
            keep = [r[1] for r in con.execute(f"PRAGMA table_info({table})") if r[1] not in columns]
            con.execute(f"CREATE TABLE {table}__old AS SELECT {', '.join(keep)} FROM {table}")
            con.execute(f"DROP TABLE {table}")
            con.execute(f"ALTER TABLE {table}__old RENAME TO {table}")
        con.commit()
        con.close()

        asyncio.run(upgrade())

        con = sqlite3.connect(_database)
        try:
            actual = {t: sorted(r[1] for r in con.execute(f"PRAGMA table_info({t})")) for t in _model_columns()}
        finally:
            con.close()
        self.assertEqual(actual, _model_columns())


if __name__ == "__main__":
    unittest.main()
