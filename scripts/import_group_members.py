from __future__ import annotations

import argparse
import csv
from pathlib import Path

from app.config import Settings
from app.db import connect, migrate
from app.acl.engine import ACLEngine


def import_members(group_chat_id: int, csv_path: Path, database_path: Path) -> int:
    required = {"user_id", "username", "full_name", "role", "status"}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames is None or not required.issubset(reader.fieldnames):
            raise ValueError(f"CSV must include columns: {', '.join(sorted(required))}")
        db = connect(database_path)
        acl = ACLEngine(db)
        count = 0
        try:
            for line_number, row in enumerate(reader, start=2):
                try:
                    user_id = int(row["user_id"])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid user_id on CSV line {line_number}") from exc
                role = row["role"].strip()
                status = row["status"].strip()
                if role not in {"member", "admin", "creator"}:
                    raise ValueError(f"Invalid role on CSV line {line_number}")
                if status not in {"member", "administrator", "creator", "restricted", "left", "kicked"}:
                    raise ValueError(f"Invalid status on CSV line {line_number}")
                expected_role = (
                    "creator" if status == "creator"
                    else "admin" if status == "administrator"
                    else "member"
                )
                if role != expected_role:
                    raise ValueError(f"Role and status do not match on CSV line {line_number}")
                acl.cache_member(
                    group_chat_id,
                    user_id,
                    row["username"].strip(),
                    row["full_name"].strip(),
                    role,
                    status,
                )
                count += 1
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description="Import verified group members into the ACL cache")
    parser.add_argument("group_chat_id", type=int)
    parser.add_argument("csv_file", type=Path)
    args = parser.parse_args()
    settings = Settings.from_env()
    control_db = settings.base_data_dir / "admin" / "control.db"
    migrate(control_db, settings.base_data_dir / "audit" / "jobs.db")
    count = import_members(args.group_chat_id, args.csv_file, control_db)
    print(f"Imported {count} member records.")


if __name__ == "__main__":
    main()
