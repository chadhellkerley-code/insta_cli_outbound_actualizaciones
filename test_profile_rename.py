import tempfile
import unittest
from pathlib import Path

from worker import database


class ProfileRenameTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_username_change_renames_profile_and_updates_profile_key(self) -> None:
        account = await database.create_local_account(
            {
                "username": "matidixzz",
                "password": "secret",
                "profile_key": "kadvincent",
            }
        )
        old_profile = database.PROFILES_DIR / "kadvincent"
        old_profile.mkdir(parents=True, exist_ok=True)

        renamed = await database.rename_account_profile_to_username(int(account["id"]), "matidixzz")

        self.assertEqual(renamed["profile_key"], "matidixzz")
        self.assertEqual(renamed["profile_status"], "ok")
        self.assertFalse(old_profile.exists())
        self.assertTrue((database.PROFILES_DIR / "matidixzz").exists())
        record = await database.get_local_account_record(int(account["id"]))
        self.assertEqual(record["profile_key"], "matidixzz")
        self.assertTrue(record["browser_profile_path"].endswith("matidixzz"))

