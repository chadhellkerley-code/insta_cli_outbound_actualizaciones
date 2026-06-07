from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List


DEFAULT_BASE_DIR = Path.home() / "InstaCliOutbound"


def _row_dicts(cursor: sqlite3.Cursor) -> List[Dict[str, Any]]:
    columns = [column[0] for column in cursor.description or []]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _table_exists(db: sqlite3.Connection, table_name: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _columns(db: sqlite3.Connection, table_name: str) -> set[str]:
    if not _table_exists(db, table_name):
        return set()
    return {row[1] for row in db.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _safe_account_slug(value: Any) -> str:
    return str(value or "").strip().replace("@", "").replace(" ", "").lower()


def _list_files(directory: Path, suffix: str) -> List[Path]:
    if not directory.exists():
        return []
    return sorted(path for path in directory.iterdir() if path.is_file() and path.name.endswith(suffix))


def _active_accounts(db: sqlite3.Connection) -> List[Dict[str, Any]]:
    if not _table_exists(db, "local_accounts"):
        return []
    return _row_dicts(
        db.execute(
            """
            SELECT *
            FROM local_accounts
            WHERE deleted_at IS NULL
              AND COALESCE(is_active, 1) = 1
            ORDER BY id ASC
            """
        )
    )


def _find_event_orphans(db: sqlite3.Connection) -> Dict[str, List[Dict[str, Any]]]:
    result: Dict[str, List[Dict[str, Any]]] = {}
    for table_name in ("account_login_events", "account_health", "account_dm_attempts", "account_health_events"):
        if not _table_exists(db, table_name):
            continue
        result[table_name] = _row_dicts(
            db.execute(
                f"""
                SELECT e.*
                FROM {table_name} e
                LEFT JOIN local_accounts a ON a.id = e.account_id
                WHERE a.id IS NULL
                ORDER BY e.account_id ASC
                LIMIT 100
                """
            )
        )
    if _table_exists(db, "campaign_dm_attempts"):
        join_conditions = ["CAST(a.id AS TEXT) = c.account_id"]
        account_columns = _columns(db, "local_accounts")
        if "account_uuid" in account_columns:
            join_conditions.append("a.account_uuid = c.account_id")
        if "normalized_username" in account_columns:
            join_conditions.append("a.normalized_username = c.account_id")
        result["campaign_dm_attempts"] = _row_dicts(
            db.execute(
                f"""
                SELECT c.*
                FROM campaign_dm_attempts c
                LEFT JOIN local_accounts a
                  ON {" OR ".join(join_conditions)}
                WHERE COALESCE(c.account_id, '') <> ''
                  AND a.id IS NULL
                ORDER BY c.updated_at DESC
                LIMIT 100
                """
            )
        )
    return result


def audit_local_state(base_dir: Path = DEFAULT_BASE_DIR) -> Dict[str, Any]:
    base_dir = base_dir.resolve()
    db_path = base_dir / "data" / "instacli.db"
    profiles_dir = base_dir / "profiles"
    runtime_dir = base_dir / "runtime"
    cookies_dir = base_dir / "cookies"
    report: Dict[str, Any] = {
        "base_dir": str(base_dir),
        "db_path": str(db_path),
        "paths": {
            "profiles": str(profiles_dir),
            "runtime": str(runtime_dir),
            "cookies": str(cookies_dir),
        },
        "active_accounts": [],
        "proxy_without_accounts": [],
        "profiles_without_account": [],
        "profile_key_mismatches": [],
        "old_browser_profile_paths": [],
        "dangling_runtime_state": [],
        "dangling_cookies": [],
        "orphan_events": {},
    }
    if not db_path.exists():
        report["error"] = "SQLite database not found."
        return report

    with sqlite3.connect(db_path) as db:
        db.row_factory = sqlite3.Row
        accounts = _active_accounts(db)
        report["active_accounts"] = [
            {
                "id": row["id"],
                "username": row["instagram_username"],
                "normalized_username": row["normalized_username"],
                "profile_key": row["profile_key"],
            }
            for row in accounts
        ]
        usernames = {_safe_account_slug(row["normalized_username"] or row["instagram_username"]) for row in accounts}
        profile_keys = {
            _safe_account_slug(row["profile_key"] or row["normalized_username"] or row["instagram_username"])
            for row in accounts
        }

        if _table_exists(db, "local_proxies"):
            proxy_columns = _columns(db, "local_proxies")
            is_pool_expr = "COALESCE(p.is_pool_proxy, 0)" if "is_pool_proxy" in proxy_columns else "0"
            report["proxy_without_accounts"] = _row_dicts(
                db.execute(
                    f"""
                    SELECT p.id, p.host, p.port, p.username, p.owned_by_account_id,
                           {is_pool_expr} AS is_pool_proxy
                    FROM local_proxies p
                    LEFT JOIN local_accounts a ON a.assigned_proxy_id = p.id AND a.deleted_at IS NULL
                    WHERE p.deleted_at IS NULL
                    GROUP BY p.id
                    HAVING COUNT(a.id) = 0
                    ORDER BY p.id ASC
                    """
                )
            )

        for account in accounts:
            username = _safe_account_slug(account["normalized_username"] or account["instagram_username"])
            profile_key = _safe_account_slug(account["profile_key"] or username)
            expected_path = profiles_dir / username
            current_path = Path(account["browser_profile_path"] or (profiles_dir / profile_key))
            if username and profile_key != username:
                report["profile_key_mismatches"].append(
                    {"id": account["id"], "username": username, "profile_key": profile_key}
                )
            if current_path.resolve(strict=False) != expected_path.resolve(strict=False):
                report["old_browser_profile_paths"].append(
                    {"id": account["id"], "username": username, "path": str(current_path)}
                )

        if profiles_dir.exists():
            for profile_dir in sorted(path for path in profiles_dir.iterdir() if path.is_dir()):
                if profile_dir.name.lower() not in profile_keys and profile_dir.name.lower() not in usernames:
                    report["profiles_without_account"].append(str(profile_dir))

        known_tokens = usernames | profile_keys
        for path in _list_files(runtime_dir, "-state.json"):
            token = path.name[: -len("-state.json")].lower()
            if token not in known_tokens:
                report["dangling_runtime_state"].append(str(path))
        for path in _list_files(cookies_dir, "-cookies.json"):
            token = path.name[: -len("-cookies.json")].lower()
            if token not in known_tokens:
                report["dangling_cookies"].append(str(path))

        report["orphan_events"] = _find_event_orphans(db)
    return report


def print_report(report: Dict[str, Any]) -> None:
    print(f"Audit base: {report['base_dir']}")
    if report.get("error"):
        print(f"ERROR: {report['error']}")
        return
    print(f"Active accounts: {len(report['active_accounts'])}")
    for key in (
        "proxy_without_accounts",
        "profiles_without_account",
        "profile_key_mismatches",
        "old_browser_profile_paths",
        "dangling_runtime_state",
        "dangling_cookies",
    ):
        print(f"{key}: {len(report[key])}")
    orphan_total = sum(len(rows) for rows in report["orphan_events"].values())
    print(f"orphan_events: {orphan_total}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit InstaCliOutbound local state without deleting anything.")
    parser.add_argument("--base-dir", type=Path, default=DEFAULT_BASE_DIR)
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON.")
    args = parser.parse_args()
    report = audit_local_state(args.base_dir)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True))
        return
    print_report(report)


if __name__ == "__main__":
    main()
