"""Regression tests for SQLite connection cleanup across thread lifetimes."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.db import AccountDB


def is_open(conn):
    try:
        conn.execute("SELECT 1").fetchone()
    except sqlite3.ProgrammingError as exc:
        assert "closed database" in str(exc)
        return False
    return True


def new_thread_connection(db):
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(db._conn).result(timeout=10)


@pytest.fixture
def db(tmp_path):
    store = AccountDB(tmp_path / "review.sqlite")
    yield store
    store.close()


def test_ended_thread_connections_are_reclaimed_on_new_connection(db):
    main = db._conn()
    old = [new_thread_connection(db) for _ in range(64)]
    latest = new_thread_connection(db)
    assert all(not is_open(conn) for conn in old)
    assert is_open(main)
    assert is_open(latest)


def test_live_workers_stay_usable_and_committed_rows_survive_cleanup(db):
    main = db._conn()
    count = 8
    ready = threading.Barrier(count + 1, timeout=15)
    release = threading.Event()
    connections = []
    guard = threading.Lock()

    def worker(index):
        conn = db._conn()
        db.import_lines(f"review{index}@example.test----test-password----JBSWY3DPEHPK3PXP")
        with guard:
            connections.append(conn)
        ready.wait()
        assert release.wait(15)
        assert conn.execute("SELECT COUNT(*) FROM child_accounts").fetchone()[0] == count

    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(worker, index) for index in range(count)]
        try:
            ready.wait()
            probe = new_thread_connection(db)
            assert all(is_open(conn) for conn in connections)
            assert is_open(main)
        finally:
            release.set()
        for future in futures:
            future.result(timeout=15)

    latest = new_thread_connection(db)
    assert all(not is_open(conn) for conn in connections)
    assert not is_open(probe)
    assert is_open(latest)
    assert main.execute("SELECT COUNT(*) FROM child_accounts").fetchone()[0] == count


def test_explicit_close_releases_all_connections_and_can_reopen(db):
    db.import_lines("close@example.test----test-password----JBSWY3DPEHPK3PXP")
    connections = [db._conn()] + [new_thread_connection(db) for _ in range(4)]
    db.close()
    assert all(not is_open(conn) for conn in connections)
    assert db._conn().execute("SELECT COUNT(*) FROM child_accounts").fetchone()[0] == 1


def test_existing_connection_alone_does_not_trigger_cleanup(db):
    main = db._conn()
    exited = new_thread_connection(db)
    assert db._conn() is main
    assert is_open(exited)
    new_thread_connection(db)
    assert not is_open(exited)
