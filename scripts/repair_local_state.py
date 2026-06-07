from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from audit_local_state import DEFAULT_BASE_DIR, audit_local_state


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _backup_database(base_dir: Path) -> Path:
    db_path = base_dir / "data" / "instacli.db"
    backup_dir = base_dir / "data" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"instacli-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    shutil.copy2(db_path, backup_path)
    return backup_path


def _is_inside(parent: Path, candidate: Path) -> bool:
    try:
        candidate.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def _delete_path(path: Path, allowed_root: Path, *, apply: bool) -> bool:
    if not _is_inside(allowed_root, path) or not path.exists():
        return False
    if not apply:
        return True
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    return True


async def _fix_profile_names(base_dir: Path, *, apply: bool) -> List[Dict[str, Any]]:
    os.environ["INSTA_CLI_BASE"] = str(base_dir)
    from worker import database

    await database.init_db()
    changed: List[Dict[str, Any]] = []
    with sqlite3.connect(base_dir / "data" / "instacli.db") as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT id, instagram_username, normalized_username, profile_key
            FROM local_accounts
            WHERE deleted_at IS NULL
            ORDER BY id ASC
            """
        ).fetchall()
    for row in rows:
        username = database.normalize_username(row["normalized_username"] or row["instagram_username"] or "")
        profile_key = database.resolve_account_storage_key(row["profile_key"] or "", username)
        if not username or username == profile_key:
            continue
        changed.append({"id": row["id"], "from": profile_key, "to": username})
        if apply:
            await database.rename_account_profile_to_username(int(row["id"]), username)
    return changed


async def _delete_orphan_proxies(base_dir: Path, *, apply: bool) -> Dict[str, Any]:
    os.environ["INSTA_CLI_BASE"] = str(base_dir)
    from worker import database

    await database.init_db()
    if not apply:
        report = audit_local_state(base_dir)
        garbage = [
            row
            for row in report["proxy_without_accounts"]
            if not row.get("is_pool_proxy") and not row.get("owned_by_account_id")
        ]
        owned = [
            row
            for row in report["proxy_without_accounts"]
            if not row.get("is_pool_proxy") and row.get("owned_by_account_id")
        ]
        return {
            "deleted_count": len(garbage) + len(owned),
            "deleted_proxy_ids": [int(row["id"]) for row in [*garbage, *owned]],
            "garbage_proxy_ids": [int(row["id"]) for row in garbage],
        }
    return await database.cleanup_orphan_owned_proxies()


def repair_local_state(args: argparse.Namespace) -> Dict[str, Any]:
    base_dir = args.base_dir.resolve()
    report = audit_local_state(base_dir)
    result: Dict[str, Any] = {
        "base_dir": str(base_dir),
        "apply": bool(args.apply),
        "backup": None,
        "audit": report,
        "fixed_profile_names": [],
        "deleted_orphan_proxies": {},
        "deleted_orphan_profiles": [],
    }
    if report.get("error"):
        return result

    wants_changes = args.fix_profile_names or args.delete_orphan_proxies or args.delete_orphan_profiles
    if wants_changes and args.apply:
        result["backup"] = str(_backup_database(base_dir))

    if args.fix_profile_names:
        result["fixed_profile_names"] = asyncio.run(
            _fix_profile_names(base_dir, apply=bool(args.apply))
        )

    if args.delete_orphan_proxies:
        result["deleted_orphan_proxies"] = asyncio.run(
            _delete_orphan_proxies(base_dir, apply=bool(args.apply))
        )

    if args.delete_orphan_profiles:
        profiles_root = base_dir / "profiles"
        for path_text in report["profiles_without_account"]:
            path = Path(path_text)
            if _delete_path(path, profiles_root, apply=bool(args.apply)):
                result["deleted_orphan_profiles"].append(str(path))

    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Safely repair InstaCliOutbound local state.")
    parser.add_argument("--base-dir", type=Path, default=DEFAULT_BASE_DIR)
    parser.add_argument("--dry-run", action="store_true", help="Report planned changes; this is the default.")
    parser.add_argument("--apply", action="store_true", help="Actually apply selected repair operations.")
    parser.add_argument("--fix-profile-names", action="store_true")
    parser.add_argument("--delete-orphan-proxies", action="store_true")
    parser.add_argument("--delete-orphan-profiles", action="store_true")
    args = parser.parse_args()
    args.apply = bool(args.apply and not args.dry_run)
    result = repair_local_state(args)
    print(f"Repair base: {result['base_dir']}")
    print(f"Apply: {result['apply']}")
    if result.get("backup"):
        print(f"Backup: {result['backup']}")
    print(f"Profile renames: {len(result['fixed_profile_names'])}")
    print(f"Orphan proxies: {result.get('deleted_orphan_proxies', {}).get('deleted_count', 0)}")
    print(f"Orphan profiles: {len(result['deleted_orphan_profiles'])}")
    if not result["apply"]:
        print("Dry run only. Add --apply to perform selected changes.")


if __name__ == "__main__":
    main()
