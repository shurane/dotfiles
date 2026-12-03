import sqlite3

import pytest
from homelab_auth.models import HomelabAuth
from homelab_auth.services.jellyfin import select_jellyfin_user_id, upsert_jellyfin_admin_permissions


def auth() -> HomelabAuth:
    return HomelabAuth.model_validate(
        {
            "HOMELAB_USERNAME": "username",
            "HOMELAB_PASSWORD": "password",
        }
    )


def create_users_table(db: sqlite3.Connection) -> None:
    db.execute(
        """
        create table Users (
            Id text primary key,
            Username text,
            NormalizedUsername text
        )
        """
    )


def test_select_jellyfin_user_id_returns_matching_user() -> None:
    with sqlite3.connect(":memory:") as db:
        create_users_table(db)
        db.execute("insert into Users (Id, Username, NormalizedUsername) values ('abc', 'username', 'USERNAME')")

        assert select_jellyfin_user_id(db, auth()) == "abc"


def test_select_jellyfin_user_id_returns_only_user_when_no_match() -> None:
    with sqlite3.connect(":memory:") as db:
        create_users_table(db)
        db.execute("insert into Users (Id, Username, NormalizedUsername) values ('abc', 'admin', 'ADMIN')")

        assert select_jellyfin_user_id(db, auth()) == "abc"


def test_select_jellyfin_user_id_rejects_multiple_unmatched_users() -> None:
    with sqlite3.connect(":memory:") as db:
        create_users_table(db)
        db.execute("insert into Users (Id, Username, NormalizedUsername) values ('abc', 'admin', 'ADMIN')")
        db.execute("insert into Users (Id, Username, NormalizedUsername) values ('def', 'other', 'OTHER')")

        with pytest.raises(RuntimeError, match="found 2 Jellyfin users"):
            select_jellyfin_user_id(db, auth())


@pytest.mark.parametrize("with_guid_columns", [True, False])
def test_upsert_jellyfin_admin_permissions_preserves_preferences(
    with_guid_columns: bool,
) -> None:
    permission_guid = "Permission_Permissions_Guid text," if with_guid_columns else ""
    preference_guid = "Preference_Preferences_Guid text," if with_guid_columns else ""
    with sqlite3.connect(":memory:") as db:
        db.execute(
            f"""
            create table Permissions (
                Kind integer,
                {permission_guid}
                RowVersion integer,
                UserId text,
                Value integer
            )
            """
        )
        db.execute(
            f"""
            create table Preferences (
                Kind integer,
                {preference_guid}
                RowVersion integer,
                UserId text,
                Value text
            )
            """
        )
        db.execute("insert into Permissions (Kind, UserId, Value) values (99, 'abc', 0)")
        db.execute("insert into Preferences (Kind, UserId, Value) values (3, 'abc', 'en-US')")
        db.execute("insert into Preferences (Kind, UserId, Value) values (99, 'abc', 'custom')")

        upsert_jellyfin_admin_permissions(db, "abc")
        upsert_jellyfin_admin_permissions(db, "abc")

        permission_count = db.execute("select count(*) from Permissions where UserId = 'abc'").fetchone()[0]
        preference_count = db.execute("select count(*) from Preferences where UserId = 'abc'").fetchone()[0]
        stale_count = db.execute("select count(*) from Permissions where Kind = 99").fetchone()[0]
        preferences = dict(db.execute("select Kind, Value from Preferences where UserId = 'abc'"))

    assert permission_count == 24
    assert preference_count == 14
    assert stale_count == 0
    assert preferences[3] == "en-US"
    assert preferences[99] == "custom"
