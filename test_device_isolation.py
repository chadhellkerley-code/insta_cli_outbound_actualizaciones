"""
Verifica aislamiento por agent_device_id en SQLite local.

Ejecutar desde la raíz del repo:
  python test_device_isolation.py
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from worker import database


async def _count_accounts_for_device(device_id: str) -> int:
    async with database.connect_db() as db:
        cursor = await db.execute(
            """
            SELECT COUNT(*) AS total
            FROM local_accounts
            WHERE agent_device_id = ? AND deleted_at IS NULL
            """,
            (device_id,),
        )
        row = await cursor.fetchone()
    return int(row["total"] if row is not None else 0)


async def _count_rows(sql: str, params: tuple[str, str]) -> int:
    async with database.connect_db() as db:
        cursor = await db.execute(sql, params)
        row = await cursor.fetchone()
    return int(row["total"] if row is not None else 0)


async def _insert_accounts(device_id: str, usernames: list[str]) -> None:
    previous_override = os.environ.get("INSTA_CLI_DEVICE_ID_OVERRIDE")
    previous_owner_id = os.environ.get("WORKSPACE_OWNER_ID")
    os.environ["INSTA_CLI_DEVICE_ID_OVERRIDE"] = device_id
    os.environ["WORKSPACE_OWNER_ID"] = f"owner-{device_id[:8]}"
    try:
        for username in usernames:
            await database.create_local_account(
                {
                    "instagram_username": username,
                    "password": "secret",
                    "is_active": True,
                }
            )
    finally:
        if previous_override is None:
            os.environ.pop("INSTA_CLI_DEVICE_ID_OVERRIDE", None)
        else:
            os.environ["INSTA_CLI_DEVICE_ID_OVERRIDE"] = previous_override
        if previous_owner_id is None:
            os.environ.pop("WORKSPACE_OWNER_ID", None)
        else:
            os.environ["WORKSPACE_OWNER_ID"] = previous_owner_id


async def _insert_scope_data(device_id: str, owner_id: str) -> None:
    previous_device_id = os.environ.get("INSTA_CLI_DEVICE_ID_OVERRIDE")
    previous_owner_id = os.environ.get("WORKSPACE_OWNER_ID")
    os.environ["INSTA_CLI_DEVICE_ID_OVERRIDE"] = device_id
    os.environ["WORKSPACE_OWNER_ID"] = owner_id
    try:
        await database.save_local_lead({"username": f"{owner_id}-lead", "status": "libre", "source": "test"})
        await database.save_local_message_variant({"title": f"{owner_id}-message", "body": "hola"})
        await database.save_local_workspace_settings(
            {
                "messages_per_account": 11,
                "min_delay_seconds": 22,
                "max_delay_seconds": 33,
                "max_failures": 4,
                "simultaneous_workers": 2,
                "accounts_per_worker": 3,
            }
        )
    finally:
        if previous_device_id is None:
            os.environ.pop("INSTA_CLI_DEVICE_ID_OVERRIDE", None)
        else:
            os.environ["INSTA_CLI_DEVICE_ID_OVERRIDE"] = previous_device_id
        if previous_owner_id is None:
            os.environ.pop("WORKSPACE_OWNER_ID", None)
        else:
            os.environ["WORKSPACE_OWNER_ID"] = previous_owner_id


async def run() -> None:
    temp_dir = Path(tempfile.mkdtemp(prefix="instacli-device-test-"))
    db_path = temp_dir / "instacli.db"
    marker_path = temp_dir / ".legacy-db-migrated"

    previous_db = database.DATABASE_FILE
    previous_marker = database.MIGRATION_MARKER_FILE
    previous_localappdata = os.environ.get("LOCALAPPDATA")

    database.DATABASE_FILE = db_path
    database.MIGRATION_MARKER_FILE = marker_path
    database.DATA_DIR = temp_dir
    os.environ["LOCALAPPDATA"] = str(temp_dir.parent)
    db_path.touch()
    marker_path.write_text("created_for_test=1\n", encoding="utf-8")

    device_a = "a" * 64
    device_b = "b" * 64

    try:
        await database.init_db()

        await _insert_accounts(device_a, ["device_a_1", "device_a_2", "device_a_3"])
        await _insert_accounts(device_b, ["device_b_1", "device_b_2"])
        await _insert_scope_data(device_a, f"owner-{device_a[:8]}")
        await _insert_scope_data(device_b, f"owner-{device_b[:8]}")

        count_a = await _count_accounts_for_device(device_a)
        count_b = await _count_accounts_for_device(device_b)

        assert count_a == 3, f"device A expected 3 accounts, got {count_a}"
        assert count_b == 2, f"device B expected 2 accounts, got {count_b}"

        os.environ["INSTA_CLI_DEVICE_ID_OVERRIDE"] = device_a
        os.environ["WORKSPACE_OWNER_ID"] = f"owner-{device_a[:8]}"
        public_a = await database.list_local_accounts()
        os.environ["INSTA_CLI_DEVICE_ID_OVERRIDE"] = device_b
        os.environ["WORKSPACE_OWNER_ID"] = f"owner-{device_b[:8]}"
        public_b = await database.list_local_accounts()

        assert len(public_a) == 3, f"device A public list expected 3, got {len(public_a)}"
        assert len(public_b) == 2, f"device B public list expected 2, got {len(public_b)}"
        assert all(
            "device_b" not in (row.get("instagram_username") or "")
            for row in public_a
        ), "device A must not see device B accounts"
        assert all(
            "device_a" not in (row.get("instagram_username") or "")
            for row in public_b
        ), "device B must not see device A accounts"

        owner_a = f"owner-{device_a[:8]}"
        owner_b = f"owner-{device_b[:8]}"

        leads_a = await _count_rows(
            """
            SELECT COUNT(*) AS total
            FROM leads
            WHERE agent_device_id = ? AND client_user_id = ?
            """,
            (device_a, owner_a),
        )
        leads_b = await _count_rows(
            """
            SELECT COUNT(*) AS total
            FROM leads
            WHERE agent_device_id = ? AND client_user_id = ?
            """,
            (device_b, owner_b),
        )
        messages_a = await _count_rows(
            """
            SELECT COUNT(*) AS total
            FROM messages
            WHERE agent_device_id = ? AND client_user_id = ?
            """,
            (device_a, owner_a),
        )
        messages_b = await _count_rows(
            """
            SELECT COUNT(*) AS total
            FROM messages
            WHERE agent_device_id = ? AND client_user_id = ?
            """,
            (device_b, owner_b),
        )
        settings_a = await _count_rows(
            """
            SELECT COUNT(*) AS total
            FROM workspace_settings
            WHERE agent_device_id = ? AND client_user_id = ?
            """,
            (device_a, owner_a),
        )
        settings_b = await _count_rows(
            """
            SELECT COUNT(*) AS total
            FROM workspace_settings
            WHERE agent_device_id = ? AND client_user_id = ?
            """,
            (device_b, owner_b),
        )

        assert leads_a == 1, f"device A expected 1 lead, got {leads_a}"
        assert leads_b == 1, f"device B expected 1 lead, got {leads_b}"
        assert messages_a == 1, f"device A expected 1 message, got {messages_a}"
        assert messages_b == 1, f"device B expected 1 message, got {messages_b}"
        assert settings_a == 1, f"device A expected 1 settings row, got {settings_a}"
        assert settings_b == 1, f"device B expected 1 settings row, got {settings_b}"

        print("OK: device isolation test passed")
        print(f"  device A ({device_a[:8]}...): {count_a} accounts")
        print(f"  device B ({device_b[:8]}...): {count_b} accounts")
    finally:
        database.DATABASE_FILE = previous_db
        database.MIGRATION_MARKER_FILE = previous_marker
        if previous_localappdata is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = previous_localappdata
        os.environ.pop("INSTA_CLI_DEVICE_ID_OVERRIDE", None)
        os.environ.pop("WORKSPACE_OWNER_ID", None)


if __name__ == "__main__":
    asyncio.run(run())
