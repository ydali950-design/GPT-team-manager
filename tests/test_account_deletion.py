"""Local deletions survive automatic reconciliation until an explicit valid import."""
import sqlite3
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.config import Settings
from src.db import AccountDB, account_id_for_email, seat_cred_id
from src.matrix_engine import MatrixEngine


TOTP = "JBSWY3DPEHPK3PXP"
EMAIL = "deleted@example.com"
WORKSPACE = "ws-delete"


@pytest.fixture
def db(tmp_path):
    store = AccountDB(tmp_path / "state.db")
    yield store
    store.close()


def import_account(db, email=EMAIL, password="original-password", **kwargs):
    return db.import_lines(f"{email}----{password}----{TOTP}", **kwargs)


def legacy_profiles():
    return {"main": {"email": EMAIL, "account_id": WORKSPACE, "password": "legacy-password", "totp": TOTP}}


def sync_members(db, tmp_path, emails):
    db.upsert_mother_snapshot({
        "profile": "main",
        "account_id": WORKSPACE,
        "members": [{"email": email, "id": f"user-{i}", "role": "account-owner"} for i, email in enumerate(emails)],
        "synced_at": "2026-12-15T00:00:00+00:00",
    })
    settings = Settings(tmp_path, tmp_path / "data", tmp_path / "logs", tmp_path / "config")
    engine = MatrixEngine(settings, db)
    with patch("src.matrix_engine.list_configured_mothers", return_value=[{"profile": "main", "account_id": WORKSPACE}]):
        return engine.sync_workspace_members_to_matrix()


def test_deleted_owner_stays_deleted_after_reopen_and_repeated_migration(db):
    profiles = legacy_profiles()
    before = deepcopy(profiles)
    assert db.migrate_legacy_mothers_to_unified(profiles) == 2
    db.upsert_mother_snapshot({"profile": "main", "email": EMAIL, "account_id": WORKSPACE})
    snapshots = db.list_mother_snapshots()
    assert db.delete_accounts([account_id_for_email(EMAIL)], skip_running=True) == 1
    db.close()

    reopened = AccountDB(db.db_path)
    try:
        for _ in range(3):
            assert reopened.migrate_legacy_mothers_to_unified(profiles) == 0
            assert reopened.get_account_by_email(EMAIL) is None
            assert reopened.list_seat_credentials(email=EMAIL) == []
        assert reopened.list_mother_snapshots() == snapshots
        assert profiles == before
    finally:
        reopened.close()


def test_deleted_account_is_not_restored_from_member_snapshot_or_late_write(db, tmp_path):
    import_account(db)
    import_account(db, "kept@example.com")
    db.upsert_seat_credential(EMAIL, WORKSPACE, access_token="deleted-token")
    kept_id = db.upsert_seat_credential("kept@example.com", WORKSPACE, access_token="keep-token", refresh_token="keep-refresh")
    assert db.delete_accounts([account_id_for_email(EMAIL)]) == 1

    for _ in range(2):
        assert sync_members(db, tmp_path, [EMAIL, "kept@example.com"]) == 0
    assert db.upsert_seat_credential(EMAIL, "ws-other", access_token="late-result") == ""
    assert db.get_account_by_email(EMAIL) is None
    assert db.list_seat_credentials(email=EMAIL) == []
    kept = db.get_seat_credential(kept_id, include_secrets=True)
    assert kept["access_token"] == "keep-token"
    assert kept["refresh_token"] == "keep-refresh"


def test_explicit_valid_reimport_restores_account_and_seats_without_legacy_overwrite(db, tmp_path):
    profiles = legacy_profiles()
    db.migrate_legacy_mothers_to_unified(profiles)
    db.delete_accounts([account_id_for_email(EMAIL)])
    assert db.import_lines(f"{EMAIL}----invalid")["skipped"] == 1
    assert db.migrate_legacy_mothers_to_unified(profiles) == 0
    assert import_account(db, EMAIL.upper(), "new-password")["added"] == 1
    db.migrate_legacy_mothers_to_unified(profiles)
    assert sync_members(db, tmp_path, [EMAIL]) == 0
    account = db.get_account_by_email(EMAIL, include_secrets=True)
    assert account["password"] == "new-password"
    assert account["totp_secret"] == TOTP
    assert len(db.list_seat_credentials(email=EMAIL)) == 1
    assert db.upsert_seat_credential(EMAIL, "ws-other", access_token="new-token")


def test_skip_running_only_marks_deleted_rows_and_keeps_running_logs(db):
    import_account(db)
    import_account(db, "running@example.com")
    deleted_id = account_id_for_email(EMAIL)
    running_id = account_id_for_email("running@example.com")
    db.update_fields(running_id, status="running")
    db.upsert_seat_credential(EMAIL, WORKSPACE)
    kept_id = db.upsert_seat_credential("running@example.com", WORKSPACE, access_token="keep-token")
    db.append_log(deleted_id, "deleted account log")
    db.append_log(running_id, "running account log")

    assert db.delete_accounts([deleted_id, running_id, deleted_id, "missing-id"], skip_running=True) == 1
    assert db.get_account_by_email(EMAIL) is None
    assert db.get_account(running_id)["status"] == "running"
    assert any("running account log" in line for line in db.get_account_logs(running_id))
    assert db.get_account_logs(deleted_id) == []
    assert db.get_seat_credential(kept_id, include_secrets=True)["access_token"] == "keep-token"
    assert db.delete_accounts([running_id], skip_running=True) == 0
    assert db.upsert_seat_credential("running@example.com", "ws-other")


def test_missing_id_does_not_block_future_automatic_import(db):
    assert db.delete_accounts([account_id_for_email(EMAIL)], skip_running=True) == 0
    assert db.migrate_legacy_mothers_to_unified(legacy_profiles()) == 2


def test_validated_profile_reimport_can_restore_only_selected_email(db):
    profiles = legacy_profiles()
    profiles["other"] = {"email": "other@example.com", "account_id": WORKSPACE}
    assert db.migrate_legacy_mothers_to_unified(profiles) == 4
    db.delete_accounts([account_id_for_email(EMAIL), account_id_for_email("other@example.com")])
    assert db.clear_local_deletions([EMAIL.upper()]) == 1
    assert db.migrate_legacy_mothers_to_unified(profiles) == 2
    assert db.get_account_by_email(EMAIL) is not None
    assert db.get_account_by_email("other@example.com") is None
    assert db.list_seat_credentials(email="other@example.com") == []


def test_seat_only_deletion_survives_restart_migration_and_sync(db, tmp_path):
    profiles = legacy_profiles()
    db.migrate_legacy_mothers_to_unified(profiles)
    kept_id = db.upsert_seat_credential(EMAIL, "ws-kept", access_token="keep-token")
    assert db.delete_seat_credentials([seat_cred_id(EMAIL, WORKSPACE)]) == 1
    db.close()
    reopened = AccountDB(db.db_path)
    try:
        for _ in range(2):
            assert reopened.migrate_legacy_mothers_to_unified(profiles) == 0
            assert sync_members(reopened, tmp_path, [EMAIL]) == 0
        assert reopened.get_account_by_email(EMAIL) is not None
        assert reopened.get_seat_credential(seat_cred_id(EMAIL, WORKSPACE)) is None
        assert reopened.get_seat_credential(kept_id, include_secrets=True)["access_token"] == "keep-token"
        version = reopened.version()
        result = import_account(reopened, password="ignored-password", overwrite_secrets=False)
        assert result["skipped"] == 1
        assert reopened.version() > version
        assert sync_members(reopened, tmp_path, [EMAIL]) == 1
        assert reopened.get_account_by_email(EMAIL, include_secrets=True)["password"] == "legacy-password"
        assert reopened.get_seat_credential(kept_id, include_secrets=True)["access_token"] == "keep-token"
    finally:
        reopened.close()


def test_failed_account_deletion_rolls_back_markers_seats_and_logs(db):
    import_account(db)
    aid = account_id_for_email(EMAIL)
    cid = db.upsert_seat_credential(EMAIL, WORKSPACE, access_token="keep-token")
    db.append_log(aid, "keep log")
    db.flush_logs()
    conn = db._conn()
    conn.execute("CREATE TRIGGER refuse_account_delete BEFORE DELETE ON child_accounts BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    conn.commit()
    version = db.version()

    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        db.delete_accounts([aid])
    assert not conn.in_transaction
    assert db.version() == version
    assert db.get_account(aid) is not None
    assert db.get_seat_credential(cid, include_secrets=True)["access_token"] == "keep-token"
    assert any("keep log" in line for line in db.get_account_logs(aid))
    assert db.upsert_seat_credential(EMAIL, "ws-other")


def test_failed_reimport_keeps_deletion_marker(db):
    db.migrate_legacy_mothers_to_unified(legacy_profiles())
    db.delete_accounts([account_id_for_email(EMAIL)])
    conn = db._conn()
    conn.execute("CREATE TRIGGER refuse_account_import BEFORE INSERT ON child_accounts BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        import_account(db)
    assert not conn.in_transaction
    conn.execute("DROP TRIGGER refuse_account_import")
    conn.commit()
    assert db.migrate_legacy_mothers_to_unified(legacy_profiles()) == 0
    assert db.upsert_seat_credential(EMAIL, WORKSPACE) == ""


def test_failed_seat_deletion_does_not_suppress_existing_seat(db):
    cid = db.upsert_seat_credential(EMAIL, WORKSPACE, access_token="keep-token")
    conn = db._conn()
    conn.execute("CREATE TRIGGER refuse_seat_delete BEFORE DELETE ON seat_credentials BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        db.delete_seat_credentials([cid])
    assert not conn.in_transaction
    assert db.upsert_seat_credential(EMAIL, WORKSPACE, refresh_token="new-refresh") == cid
    seat = db.get_seat_credential(cid, include_secrets=True)
    assert seat["access_token"] == "keep-token"
    assert seat["refresh_token"] == "new-refresh"
