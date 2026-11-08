import threading
from datetime import datetime, timedelta, timezone

import pytest

from agentcommit.leases import (Lease, LeaseConflict, LeaseError, acquire, active, conflicts,
                                overlaps, release, renew)

T0 = datetime(2026, 11, 7, 12, 0, 0, tzinfo=timezone.utc)
A = "session-a"
B = "session-b"
C = "session-c"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def take(db, path, mode="write", holder=A, now=T0, repo="myapp", **kw):
    return acquire(db, repo=repo, path=path, mode=mode, holder=holder, now=now, **kw)


# --- overlaps ---

@pytest.mark.parametrize("a,b,ok", [
    ("src/billing", "src/billing", True),
    ("src/billing", "src/billing/a.py", True),
    ("src/billing/a.py", "src/billing", True),
    ("src", "src/billing/a.py", True),
    ("src/billing", "src/billing2", False),
    ("src/billing", "src/billing2/a.py", False),
    ("src/a.py", "src/a.pyc", False),
    ("", "anything", True),
    ("x", "", True),
    ("docs", "src", False),
])
def test_overlaps(a, b, ok):
    assert overlaps(a, b) is ok


# --- acquire ---

def test_acquire_returns_lease(db):
    lease = take(db, "src/billing/", ttl_seconds=120)
    assert isinstance(lease, Lease)
    assert len(lease.id) == 16
    assert lease.repo == "myapp"
    assert lease.path == "src/billing"
    assert lease.mode == "write"
    assert lease.holder == A
    assert lease.created_at == T0
    assert lease.expires_at == T0 + timedelta(seconds=120)
    assert lease.released_at is None


def test_default_ttl_ten_minutes(db):
    assert take(db, "a.py").expires_at == T0 + timedelta(minutes=10)


def test_whole_repo_lease(db):
    assert take(db, "").path == ""
    with pytest.raises(LeaseConflict):
        take(db, "any/file.py", holder=B)


@pytest.mark.parametrize("first,second,clash", [
    ("write", "write", True),
    ("write", "read", True),
    ("read", "write", True),
    ("read", "read", False),
])
def test_mode_combinations(db, first, second, clash):
    l1 = take(db, "src/a.py", mode=first, holder=A)
    if clash:
        with pytest.raises(LeaseConflict) as exc:
            take(db, "src/a.py", mode=second, holder=B)
        assert [l.id for l in exc.value.conflicts] == [l1.id]
        assert isinstance(exc.value, LeaseError)
    else:
        take(db, "src/a.py", mode=second, holder=B)


def test_overlapping_paths_clash(db):
    take(db, "src/billing", holder=A)
    with pytest.raises(LeaseConflict):
        take(db, "src/billing/pay.py", holder=B)
    with pytest.raises(LeaseConflict):
        take(db, "src", holder=B)
    take(db, "src/billing2/x.py", holder=B)  # no overlap


def test_other_repo_no_clash(db):
    take(db, "a.py", holder=A, repo="one")
    take(db, "a.py", holder=B, repo="two")


def test_conflict_writes_nothing(db):
    take(db, "a.py", holder=A)
    with pytest.raises(LeaseConflict):
        take(db, "a.py", holder=B)
    assert [l.holder for l in active(db, "myapp", now=T0)] == [A]


def test_conflict_lists_all_clashing_sorted(db):
    r1 = take(db, "src/a.py", mode="read", holder=A, now=T0)
    r2 = take(db, "src/b.py", mode="read", holder=C, now=T0 + timedelta(seconds=1))
    with pytest.raises(LeaseConflict) as exc:
        take(db, "src", mode="write", holder=B, now=T0 + timedelta(seconds=2))
    assert [l.id for l in exc.value.conflicts] == [r1.id, r2.id]


def test_same_holder_renews_same_id(db):
    l1 = take(db, "a.py", mode="read", ttl_seconds=60)
    l2 = take(db, "a.py", mode="read", ttl_seconds=600, now=T0 + timedelta(seconds=30))
    assert l2.id == l1.id
    assert l2.expires_at == T0 + timedelta(seconds=630)
    assert len(active(db, "myapp", now=T0 + timedelta(seconds=30))) == 1


def test_same_holder_upgrades_read_to_write(db):
    l1 = take(db, "a.py", mode="read")
    l2 = take(db, "a.py", mode="write")
    assert l2.id == l1.id and l2.mode == "write"


def test_same_holder_never_downgrades(db):
    take(db, "a.py", mode="write")
    assert take(db, "a.py", mode="read").mode == "write"


def test_upgrade_blocked_by_other_reader(db):
    take(db, "a.py", mode="read", holder=A)
    take(db, "a.py", mode="read", holder=B)
    with pytest.raises(LeaseConflict):
        take(db, "a.py", mode="write", holder=A)
    assert {l.mode for l in active(db, "myapp", now=T0)} == {"read"}


def test_same_holder_overlapping_paths_ok(db):
    take(db, "src", holder=A)
    l2 = take(db, "src/a.py", holder=A)
    assert len(active(db, "myapp", now=T0)) == 2
    assert l2.path == "src/a.py"


# --- expiry ---

def test_expired_lease_does_not_clash(db):
    take(db, "a.py", holder=A, ttl_seconds=60)
    l2 = take(db, "a.py", holder=B, now=T0 + timedelta(seconds=60))
    assert l2.holder == B


def test_expired_not_active(db):
    take(db, "a.py", ttl_seconds=60)
    assert len(active(db, "myapp", now=T0 + timedelta(seconds=59))) == 1
    assert active(db, "myapp", now=T0 + timedelta(seconds=60)) == []


def test_expired_same_holder_gets_lease_again(db):
    take(db, "a.py", ttl_seconds=60)
    l2 = take(db, "a.py", now=T0 + timedelta(minutes=5))
    assert l2.expires_at == T0 + timedelta(minutes=15)


# --- renew ---

def test_renew(db):
    l1 = take(db, "a.py", ttl_seconds=60)
    l2 = renew(db, l1.id, A, ttl_seconds=300, now=T0 + timedelta(seconds=30))
    assert l2.id == l1.id
    assert l2.expires_at == T0 + timedelta(seconds=330)


def test_renew_wrong_holder(db):
    l1 = take(db, "a.py")
    with pytest.raises(LeaseError):
        renew(db, l1.id, B, now=T0)


def test_renew_expired(db):
    l1 = take(db, "a.py", ttl_seconds=60)
    with pytest.raises(LeaseError):
        renew(db, l1.id, A, now=T0 + timedelta(seconds=61))


def test_renew_released_or_unknown(db):
    l1 = take(db, "a.py")
    release(db, l1.id, A, now=T0)
    with pytest.raises(LeaseError):
        renew(db, l1.id, A, now=T0)
    with pytest.raises(LeaseError):
        renew(db, "0123456789abcdef", A, now=T0)


def test_renew_missing_db(db):
    with pytest.raises(LeaseError):
        renew(db, "0123456789abcdef", A)
    assert not db.exists()


# --- release ---

def test_release(db):
    l1 = take(db, "a.py", holder=A)
    assert release(db, l1.id, A, now=T0 + timedelta(seconds=1)) is True
    assert active(db, "myapp", now=T0 + timedelta(seconds=2)) == []
    take(db, "a.py", holder=B, now=T0 + timedelta(seconds=2))
    assert release(db, l1.id, A) is False


def test_release_wrong_holder(db):
    l1 = take(db, "a.py", holder=A)
    assert release(db, l1.id, B) is False
    assert len(active(db, "myapp", now=T0)) == 1


def test_release_expired_ok(db):
    l1 = take(db, "a.py", ttl_seconds=60)
    assert release(db, l1.id, A, now=T0 + timedelta(hours=1)) is True


def test_release_unknown_and_missing_db(db):
    assert release(db, "0123456789abcdef", A) is False
    assert not db.exists()


# --- active / conflicts ---

def test_active_path_filter(db):
    a = take(db, "src/billing", holder=A, now=T0)
    b = take(db, "docs/x.md", holder=B, now=T0 + timedelta(seconds=1))
    assert [l.id for l in active(db, "myapp", now=T0 + timedelta(seconds=2))] == [a.id, b.id]
    assert [l.id for l in active(db, "myapp", path="src/billing/pay.py", now=T0 + timedelta(seconds=2))] == [a.id]
    assert active(db, "myapp", path="tests", now=T0) == []
    assert active(db, "other", now=T0) == []


def test_active_missing_db(db):
    assert active(db, "myapp") == []
    assert not db.exists()


def test_conflicts(db):
    w = take(db, "src/billing", mode="write", holder=B, now=T0)
    take(db, "docs", mode="read", holder=B, now=T0)          # read: never a conflict
    take(db, "src/mine.py", mode="write", holder=A, now=T0)  # own lease
    found = conflicts(db, "myapp", ["src/billing/pay.py", "src/billing/x.py", "docs/a.md", "src/mine.py"], A, now=T0)
    assert [l.id for l in found] == [w.id]
    assert conflicts(db, "myapp", ["tests/t.py"], A, now=T0) == []
    assert conflicts(db, "myapp", ["src/billing/pay.py"], B, now=T0) == []


def test_conflicts_ignores_expired_and_released(db):
    w = take(db, "a.py", holder=B, ttl_seconds=60)
    assert conflicts(db, "myapp", ["a.py"], A, now=T0 + timedelta(seconds=61)) == []
    release(db, w.id, B)
    assert conflicts(db, "myapp", ["a.py"], A, now=T0) == []


def test_conflicts_missing_db(db):
    assert conflicts(db, "myapp", ["a.py"], A) == []
    assert not db.exists()


# --- concurrency ---

def test_concurrent_acquire_one_winner(db):
    take(db, "seed.txt", holder="seed")  # create db + table up front
    n = 8
    barrier = threading.Barrier(n)
    results = []

    def worker(i):
        barrier.wait()
        try:
            acquire(db, repo="myapp", path="hot.py", mode="write", holder=f"h{i}")
            results.append("ok")
        except LeaseConflict:
            results.append("conflict")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1
    assert results.count("conflict") == n - 1
    assert len(active(db, "myapp", path="hot.py")) == 1


# --- validation ---

@pytest.mark.parametrize("kw", [
    dict(repo="../x"), dict(repo=""), dict(repo="a/b"),
    dict(path="../x"), dict(path="/abs"), dict(path=".git/config"), dict(path="a//b"),
    dict(mode="exclusive"), dict(mode=""),
    dict(holder=""), dict(holder="has space"), dict(holder="a\nb"),
    dict(ttl_seconds=0), dict(ttl_seconds=3601), dict(ttl_seconds=1.5), dict(ttl_seconds=True),
])
def test_invalid(db, kw):
    args = dict(repo="myapp", path="a.py", mode="write", holder=A)
    args.update(kw)
    with pytest.raises(ValueError):
        acquire(db, **args)


def test_ttl_bounds_ok(db):
    take(db, "a.py", ttl_seconds=1)
    take(db, "b.py", ttl_seconds=3600)


def test_read_clashes_with_overlapping_write_of_other(db):
    take(db, "src/billing", mode="write", holder=A)
    with pytest.raises(LeaseConflict):
        take(db, "src", mode="read", holder=B)
    with pytest.raises(LeaseConflict):
        take(db, "src/billing/pay.py", mode="read", holder=B)
