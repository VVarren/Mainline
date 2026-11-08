from datetime import datetime, timezone

import pytest

import agentcommit.audit as audit
from agentcommit.audit import recent, record

T0 = datetime(2026, 11, 7, 12, 0, 0, tzinfo=timezone.utc)
KEYS = {"id", "ts", "token_id", "session_id", "repo", "method", "path", "status", "detail"}


@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def test_record_and_recent(db):
    record(db, method="POST", path="/repos/myapp/changes", status=201, token_id="t1",
           session_id="s1", repo="myapp", detail="committed", now=T0)
    rows = recent(db)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == KEYS
    assert row["ts"] == T0.isoformat()
    assert row["method"] == "POST"
    assert row["path"] == "/repos/myapp/changes"
    assert row["status"] == 201
    assert row["token_id"] == "t1"
    assert row["session_id"] == "s1"
    assert row["repo"] == "myapp"
    assert row["detail"] == "committed"


def test_optional_fields_none(db):
    record(db, method="GET", path="/x", status=401)
    row = recent(db)[0]
    assert row["token_id"] is None and row["session_id"] is None
    assert row["repo"] is None and row["detail"] is None


def test_default_ts_is_utc_now(db):
    record(db, method="GET", path="/x", status=200)
    ts = datetime.fromisoformat(recent(db)[0]["ts"])
    assert ts.tzinfo is not None
    assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 60


def test_newest_first(db):
    for i in range(5):
        record(db, method="GET", path=f"/p{i}", status=200)
    assert [r["path"] for r in recent(db)] == ["/p4", "/p3", "/p2", "/p1", "/p0"]


def test_limit(db):
    for i in range(5):
        record(db, method="GET", path=f"/p{i}", status=200)
    assert [r["path"] for r in recent(db, limit=2)] == ["/p4", "/p3"]


@pytest.mark.parametrize("limit", [0, -1, 1001, 2.5, "10", True])
def test_bad_limit(db, limit):
    with pytest.raises(ValueError):
        recent(db, limit=limit)


def test_bad_limit_on_missing_db(db):
    with pytest.raises(ValueError):
        recent(db, limit=0)


def test_filters(db):
    record(db, method="GET", path="/a", status=200, token_id="t1", repo="r1")
    record(db, method="GET", path="/b", status=200, token_id="t2", repo="r1")
    record(db, method="GET", path="/c", status=200, token_id="t1", repo="r2")
    assert [r["path"] for r in recent(db, token_id="t1")] == ["/c", "/a"]
    assert [r["path"] for r in recent(db, repo="r1")] == ["/b", "/a"]
    assert [r["path"] for r in recent(db, token_id="t1", repo="r1")] == ["/a"]
    assert recent(db, token_id="nope") == []


def test_query_string_dropped(db):
    record(db, method="GET", path="/repos/x/file?path=secret.txt&rev=main", status=200)
    assert recent(db)[0]["path"] == "/repos/x/file"


def test_detail_truncated(db):
    record(db, method="GET", path="/x", status=500, detail="y" * 2000)
    assert recent(db)[0]["detail"] == "y" * 500


def test_missing_db_returns_empty_and_not_created(db):
    assert recent(db) == []
    assert not db.exists()
    assert not db.parent.exists()


def test_parameterized(db):
    evil = "'; DROP TABLE audit; --"
    record(db, method="GET", path="/x", status=200, detail=evil, repo=evil)
    assert recent(db, repo=evil)[0]["detail"] == evil


def test_no_update_or_delete_api():
    public = [n for n in dir(audit) if not n.startswith("_")]
    assert not any(n.startswith(("delete", "update", "clear", "purge")) for n in public)


def test_existing_db_without_audit_table(db):
    import sqlite3
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tokens (id TEXT)")
    conn.commit()
    conn.close()
    assert recent(db) == []
