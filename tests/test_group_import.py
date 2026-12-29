import pytest

from app.db import connect, migrate
from scripts.import_group_members import import_members


def test_group_import_derives_roles_from_membership_status(tmp_path):
    csv_file = tmp_path / "members.csv"
    csv_file.write_text(
        "user_id,username,full_name,status\n"
        "1,member,Member,member\n"
        "2,admin,Admin,administrator\n"
        "3,owner,Owner,creator\n",
        encoding="utf-8",
    )
    database_path = tmp_path / "control.db"
    migrate(database_path, tmp_path / "jobs.db")

    assert import_members(-100123, csv_file, database_path) == 3
    database = connect(database_path)
    rows = database.execute(
        """SELECT user_id,role,status FROM group_members_cache
        WHERE group_chat_id=-100123 ORDER BY user_id"""
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        (1, "member", "member"),
        (2, "admin", "administrator"),
        (3, "creator", "creator"),
    ]
    database.close()


def test_group_import_rejects_role_that_disagrees_with_status(tmp_path):
    csv_file = tmp_path / "members.csv"
    csv_file.write_text(
        "user_id,username,full_name,status,role\n"
        "1,member,Member,member,creator\n",
        encoding="utf-8",
    )
    database_path = tmp_path / "control.db"
    migrate(database_path, tmp_path / "jobs.db")

    with pytest.raises(ValueError, match="Role and status do not match"):
        import_members(-100123, csv_file, database_path)

    database = connect(database_path)
    assert database.execute("SELECT COUNT(*) FROM group_members_cache").fetchone()[0] == 0
    database.close()
