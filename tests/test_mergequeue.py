import threading
from datetime import datetime

import pytest

from agentcommit.mergequeue import (QueueEntry, enqueue, finish, get, list_entries, next_batch,
                                    remove, requeue_testing)

S1 = "1" * 40
S2 = "2" * 40
S3 = "3" * 40
SID = "session-a"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def add(db, branch, sha=S1, repo="myapp", **kw):
    return enqueue(db, repo=repo, branch=branch, sha=sha, **kw)


# --- enqueue / get ---

def test_enqueue(db):
    e = add(db, "agent/a", session_id=SID)
    assert isinstance(e, QueueEntry)
    assert len(e.id) == 16
    assert (e.repo, e.branch, e.sha, e.session_id) == ("myapp", "agent/a", S1, SID)
    assert e.status == "queued" and e.flaky is False
    assert e.log is None and e.merged_sha is None
    assert e.created_at.tzinfo is not None and e.updated_at.tzinfo is not None
    assert get(db, e.id) == e


def test_get_unknown(db):
    add(db, "agent/a")
    assert get(db, "0123456789abcdef") is None


def test_duplicate_while_queued_or_testing(db):
    add(db, "agent/a")
    with pytest.raises(ValueError):
        add(db, "agent/a", sha=S2)
    next_batch(db, "myapp", 1)
    with pytest.raises(ValueError):
        add(db, "agent/a", sha=S2)


def test_requeue_after_finished(db):
    e = add(db, "agent/a")
    next_batch(db, "myapp", 1)
    finish(db, e.id, status="rejected")
    again = add(db, "agent/a", sha=S2)
    assert again.status == "queued"


def test_same_branch_other_repo_ok(db):
    add(db, "agent/a", repo="one")
    add(db, "agent/a", repo="two")


# --- list ---

def test_list_oldest_first(db):
    ids = [add(db, f"agent/{n}").id for n in "abc"]
    assert [e.id for e in list_entries(db, "myapp")] == ids
    assert list_entries(db, "other") == []


def test_list_status_filter(db):
    a = add(db, "agent/a")
    b = add(db, "agent/b")
    next_batch(db, "myapp", 1)
    assert [e.id for e in list_entries(db, "myapp", status="testing")] == [a.id]
    assert [e.id for e in list_entries(db, "myapp", status="queued")] == [b.id]
    with pytest.raises(ValueError):
        list_entries(db, "myapp", status="bogus")


# --- next_batch ---

def test_next_batch(db):
    a, b, c = (add(db, f"agent/{n}") for n in "abc")
    batch = next_batch(db, "myapp", 2)
    assert [e.id for e in batch] == [a.id, b.id]
    assert all(e.status == "testing" for e in batch)
    assert get(db, a.id).status == "testing"
    assert get(db, c.id).status == "queued"
    assert [e.id for e in next_batch(db, "myapp", 5)] == [c.id]
    assert next_batch(db, "myapp", 5) == []


def test_next_batch_other_repo(db):
    add(db, "agent/a", repo="one")
    assert next_batch(db, "two", 5) == []


@pytest.mark.parametrize("size", [0, -1, 1.5, "2", True])
def test_next_batch_bad_size(db, size):
    add(db, "agent/a")
    with pytest.raises(ValueError):
        next_batch(db, "myapp", size)


def test_next_batch_atomic(db):
    for i in range(6):
        add(db, f"agent/b{i}")
    barrier = threading.Barrier(2)
    results = [[], []]

    def worker(i):
        barrier.wait()
        results[i] = next_batch(db, "myapp", 3)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ids = [e.id for r in results for e in r]
    assert len(ids) == 6
    assert len(set(ids)) == 6


# --- finish ---

def test_finish_merged(db):
    e = add(db, "agent/a")
    next_batch(db, "myapp", 1)
    done = finish(db, e.id, status="merged", merged_sha=S3, flaky=True, log="ok")
    assert done.status == "merged" and done.merged_sha == S3 and done.flaky is True and done.log == "ok"
    assert done.updated_at >= done.created_at
    assert get(db, e.id) == done


def test_finish_back_to_queued(db):
    e = add(db, "agent/a")
    next_batch(db, "myapp", 1)
    assert finish(db, e.id, status="queued").status == "queued"
    assert [x.id for x in next_batch(db, "myapp", 1)] == [e.id]


def test_finish_log_keeps_end(db):
    e = add(db, "agent/a")
    log = "x" * 30000 + "THE END"
    assert finish(db, e.id, status="rejected", log=log).log == log[-20000:]
    assert get(db, e.id).log.endswith("THE END")


@pytest.mark.parametrize("status", ["testing", "removed", "bogus"])
def test_finish_bad_status(db, status):
    e = add(db, "agent/a")
    with pytest.raises(ValueError):
        finish(db, e.id, status=status)


def test_finish_bad_merged_sha(db):
    e = add(db, "agent/a")
    with pytest.raises(ValueError):
        finish(db, e.id, status="merged", merged_sha="nope")


def test_finish_unknown(db):
    add(db, "agent/a")
    with pytest.raises(KeyError):
        finish(db, "0123456789abcdef", status="merged")


# --- remove / requeue ---

def test_remove(db):
    e = add(db, "agent/a")
    assert remove(db, e.id) is True
    assert get(db, e.id).status == "removed"
    assert remove(db, e.id) is False
    assert next_batch(db, "myapp", 5) == []


def test_remove_only_queued(db):
    e = add(db, "agent/a")
    next_batch(db, "myapp", 1)
    assert remove(db, e.id) is False
    assert get(db, e.id).status == "testing"


def test_requeue_testing(db):
    a, b = add(db, "agent/a"), add(db, "agent/b")
    add(db, "agent/x", repo="other")
    next_batch(db, "myapp", 2)
    next_batch(db, "other", 1)
    assert requeue_testing(db, "myapp") == 2
    assert {get(db, a.id).status, get(db, b.id).status} == {"queued"}
    assert list_entries(db, "other", status="testing") != []


# --- missing db ---

def test_missing_db_reads(db):
    assert get(db, "0123456789abcdef") is None
    assert list_entries(db, "myapp") == []
    assert next_batch(db, "myapp", 3) == []
    assert remove(db, "0123456789abcdef") is False
    assert requeue_testing(db, "myapp") == 0
    with pytest.raises(KeyError):
        finish(db, "0123456789abcdef", status="merged")
    assert not db.exists()


# --- validation ---

@pytest.mark.parametrize("kw", [
    dict(repo="../x"), dict(repo=""),
    dict(branch=""), dict(branch="-x"), dict(branch="/x"), dict(branch="agent/"),
    dict(branch="a..b"), dict(branch="a//b"), dict(branch="x.lock"), dict(branch="has space"),
    dict(sha="abc"), dict(sha="G" * 40), dict(sha="A" * 40),
    dict(session_id="has space"), dict(session_id=""),
])
def test_invalid(db, kw):
    args = dict(repo="myapp", branch="agent/a", sha=S1)
    args.update(kw)
    with pytest.raises(ValueError):
        enqueue(db, **args)


def test_parameterized(db):
    e = add(db, "agent/a")
    finish(db, e.id, status="rejected", log="'; DROP TABLE queue; --")
    assert get(db, e.id).log == "'; DROP TABLE queue; --"
    assert len(list_entries(db, "myapp")) == 1


def test_existing_db_without_queue_table(db):
    import sqlite3
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tokens (id TEXT)")
    conn.commit()
    conn.close()
    assert next_batch(db, "myapp", 3) == []
    assert list_entries(db, "myapp") == []
    assert requeue_testing(db, "myapp") == 0
