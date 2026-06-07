import sqlite3
import tempfile
import unittest
from pathlib import Path

from worker import database


class ProxyCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base_dir = Path(self.tempdir.name)
        self.originals = {
            "base_path": database.base_path,
            "DATA_DIR": database.DATA_DIR,
            "DATABASE_FILE": database.DATABASE_FILE,
            "PROFILES_DIR": database.PROFILES_DIR,
            "COOKIES_DIR": database.COOKIES_DIR,
            "STATE_DIR": database.STATE_DIR,
        }
        database.base_path = self.base_dir
        database.DATA_DIR = self.base_dir / "data"
        database.DATABASE_FILE = database.DATA_DIR / "instacli.db"
        database.PROFILES_DIR = self.base_dir / "profiles"
        database.COOKIES_DIR = self.base_dir / "cookies"
        database.STATE_DIR = self.base_dir / "runtime"
        for path in (database.DATA_DIR, database.PROFILES_DIR, database.COOKIES_DIR, database.STATE_DIR):
            path.mkdir(parents=True, exist_ok=True)
        await database.init_db()

    async def asyncTearDown(self) -> None:
        for name, value in self.originals.items():
            setattr(database, name, value)
        self.tempdir.cleanup()

    async def test_cleanup_deletes_ownerless_non_pool_proxy(self) -> None:
        now = database._utc_now()
        async with database.connect_db() as db:
            cursor = await db.execute(
                """
                INSERT INTO local_proxies (
                    host, port, username, password, owned_by_account_id, is_pool_proxy,
                    deleted_at, created_at, updated_at
                ) VALUES ('127.0.0.3', 8080, '', 'pw', NULL, 0, NULL, ?, ?)
                """,
                (now, now),
            )
            proxy_id = int(cursor.lastrowid)
            await db.commit()

        result = await database.cleanup_orphan_owned_proxies()

        self.assertIn(proxy_id, result["deleted_proxy_ids"])
        self.assertIn(proxy_id, result["garbage_proxy_ids"])
        with sqlite3.connect(database.DATABASE_FILE) as db:
            self.assertIsNone(db.execute("SELECT id FROM local_proxies WHERE id = ?", (proxy_id,)).fetchone())

