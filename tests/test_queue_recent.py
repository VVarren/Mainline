import sqlite3

import pytest

from mainline import mergequeue
from mainline.mergequeue import enqueue, finish, next_batch, recent, remove

S = "1" * 40


@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def add(db, branch, repo="myapp"):
    return enqueue(db, repo=repo, branch=branch, sha=S)


def test_newest_first(db):
    a, b, c = add(db, "agent/a"), add(db, "agent/b"), add(db, "agent/c")
    assert [e.id for e in recent(db, "myapp")] == [c.id, b.id, a.id]


def test_updates_move_to_top(db):
    a, b = add(db, "agent/a"), add(db, "agent/b")
    next_batch(db, "myapp", 1)                     # a -> testing
    finish(db, a.id, status="merged", merged_sha="2" * 40)
    got = recent(db, "myapp")
    assert [e.id for e in got] == [a.id, b.id]
    assert got[0].status == "merged" and got[0].merged_sha == "2" * 40


def test_all_statuses_included(db):
    q = add(db, "agent/q")
    t = add(db, "agent/t")
    m = add(db, "agent/m")
    r = add(db, "agent/r")
    x = add(db, "agent/x")
    v = add(db, "agent/v")
    next_batch(db, "myapp", 6)
    finish(db, q.id, status="queued")
    finish(db, m.id, status="merged", merged_sha="2" * 40)
    finish(db, r.id, status="rejected", log="CI failed")
    finish(db, v.id, status="reverted", log="broke main")
    remove(db, finish(db, x.id, status="queued").id)
    statuses = {e.branch: e.status for e in recent(db, "myapp")}
    assert statuses == {"agent/q": "queued", "agent/t": "testing", "agent/m": "merged",
                        "agent/r": "rejected", "agent/x": "removed", "agent/v": "reverted"}


def test_limit(db):
    ids = [add(db, f"agent/b{i}").id for i in range(5)]
    assert [e.id for e in recent(db, "myapp", limit=2)] == [ids[4], ids[3]]
    assert len(recent(db, "myapp", limit=100)) == 5


@pytest.mark.parametrize("limit", [0, -1, 101, 2.5, "3", True])
def test_bad_limit(db, limit):
    add(db, "agent/a")
    with pytest.raises(ValueError):
        recent(db, "myapp", limit=limit)


def test_bad_limit_checked_before_missing_db(db):
    with pytest.raises(ValueError):
        recent(db, "myapp", limit=0)


def test_other_repo_excluded(db):
    add(db, "agent/a", repo="other")
    mine = add(db, "agent/b")
    assert [e.id for e in recent(db, "myapp")] == [mine.id]


def test_missing_db(db):
    assert recent(db, "myapp") == []
    assert not db.exists()


def test_db_without_table(db):
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tokens (id TEXT)")
    conn.commit()
    conn.close()
    assert recent(db, "myapp") == []


def test_returns_queue_entries(db):
    add(db, "agent/a")
    assert all(isinstance(e, mergequeue.QueueEntry) for e in recent(db, "myapp"))
