import sqlite3
import tempfile
import unittest
from pathlib import Path

from worker import database


class AccountCleanupTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_delete_account_removes_profile_snapshots_and_owned_proxy(self) -> None:
        account = await database.create_local_account(
            {
                "username": "cleanup_user",
                "password": "secret",
                "proxy": {"host": "127.0.0.1", "port": 8080, "username": "", "password": "pw"},
            }
        )
        account_id = int(account["id"])
        profile_dir = database.PROFILES_DIR / "cleanup_user"
        profile_dir.mkdir(parents=True, exist_ok=True)
        state_file = database.STATE_DIR / "cleanup_user-state.json"
        cookie_file = database.COOKIES_DIR / "cleanup_user-cookies.json"
        state_file.write_text("{}", encoding="utf-8")
        cookie_file.write_text("{}", encoding="utf-8")

        result = await database.hard_delete_local_account_complete(account_id)

        self.assertEqual(result["deleted_account_id"], account_id)
        self.assertFalse(profile_dir.exists())
        self.assertFalse(state_file.exists())
        self.assertFalse(cookie_file.exists())
        with sqlite3.connect(database.DATABASE_FILE) as db:
            self.assertIsNone(db.execute("SELECT id FROM local_accounts WHERE id = ?", (account_id,)).fetchone())
            self.assertIsNone(db.execute("SELECT id FROM local_proxies").fetchone())

    async def test_delete_account_keeps_pool_proxy(self) -> None:
        now = database._utc_now()
        async with database.connect_db() as db:
            cursor = await db.execute(
                """
                INSERT INTO local_proxies (
                    host, port, username, password, owned_by_account_id, is_pool_proxy,
                    deleted_at, created_at, updated_at
                ) VALUES ('127.0.0.2', 8080, '', 'pw', NULL, 1, NULL, ?, ?)
                """,
                (now, now),
            )
            proxy_id = int(cursor.lastrowid)
            await db.commit()

        account = await database.create_local_account(
            {"username": "pool_user", "password": "secret", "assigned_proxy_id": proxy_id}
        )
        await database.hard_delete_local_account_complete(int(account["id"]))

        with sqlite3.connect(database.DATABASE_FILE) as db:
            self.assertIsNotNone(db.execute("SELECT id FROM local_proxies WHERE id = ?", (proxy_id,)).fetchone())

