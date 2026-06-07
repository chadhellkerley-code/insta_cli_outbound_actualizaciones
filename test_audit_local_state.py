import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.audit_local_state import audit_local_state


class AuditLocalStateTests(unittest.TestCase):
    def test_auditor_detects_orphan_profile_and_snapshots(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tempdir:
            base_dir = Path(tempdir)
            data_dir = base_dir / "data"
            profiles_dir = base_dir / "profiles"
            runtime_dir = base_dir / "runtime"
            cookies_dir = base_dir / "cookies"
            for path in (data_dir, profiles_dir, runtime_dir, cookies_dir):
                path.mkdir(parents=True, exist_ok=True)

            db_path = data_dir / "instacli.db"
            with sqlite3.connect(db_path) as db:
                db.execute(
                    """
                    CREATE TABLE local_accounts (
                        id INTEGER PRIMARY KEY,
                        instagram_username TEXT,
                        normalized_username TEXT,
                        profile_key TEXT,
                        browser_profile_path TEXT,
                        assigned_proxy_id INTEGER,
                        account_uuid TEXT,
                        is_active INTEGER,
                        deleted_at TEXT
                    )
                    """
                )
                db.execute(
                    """
                    CREATE TABLE local_proxies (
                        id INTEGER PRIMARY KEY,
                        host TEXT,
                        port INTEGER,
                        username TEXT,
                        owned_by_account_id INTEGER,
                        is_pool_proxy INTEGER,
                        deleted_at TEXT
                    )
                    """
                )
                db.execute(
                    "INSERT INTO local_accounts VALUES (1, 'newname', 'newname', 'oldname', ?, NULL, NULL, 1, NULL)",
                    (str(profiles_dir / "oldname"),),
                )
                db.execute(
                    "INSERT INTO local_proxies VALUES (1, '127.0.0.4', 8080, '', NULL, 0, NULL)"
                )
                db.commit()

            (profiles_dir / "lonely").mkdir()
            (runtime_dir / "lonely-state.json").write_text("{}", encoding="utf-8")
            (cookies_dir / "lonely-cookies.json").write_text("{}", encoding="utf-8")

            report = audit_local_state(base_dir)

            self.assertEqual(len(report["active_accounts"]), 1)
            self.assertEqual(len(report["proxy_without_accounts"]), 1)
            self.assertEqual(len(report["profiles_without_account"]), 1)
            self.assertEqual(len(report["profile_key_mismatches"]), 1)
            self.assertEqual(len(report["old_browser_profile_paths"]), 1)
            self.assertEqual(len(report["dangling_runtime_state"]), 1)
            self.assertEqual(len(report["dangling_cookies"]), 1)
