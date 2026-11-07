import sqlite3
import subprocess
from pathlib import Path

import pytest

from agentcommit.store import db_path, get_session, open_store, save_session


@pytest.fixture
def store(tmp_path):
    conn = open_store(tmp_path / "nested" / "dir" / "p.db")
    yield conn
    conn.close()


def test_open_creates_file_and_table(tmp_path):
    path = tmp_path / "a" / "b" / "p.db"
    conn = open_store(path)
    conn.close()
    assert path.exists()
    raw = sqlite3.connect(path)
    cols = {row[1] for row in raw.execute("PRAGMA table_info(sessions)")}
    raw.close()
    assert {"session_id", "transcript", "saved_at"} <= cols


def test_open_accepts_str_and_reopens(tmp_path):
    path = str(tmp_path / "p.db")
    c1 = open_store(path)
    save_session(c1, "s1", "hello")
    c1.close()
    c2 = open_store(path)
    assert get_session(c2, "s1") == "hello"
    c2.close()


def test_save_and_get(store):
    save_session(store, "s1", "transcript one")
    assert get_session(store, "s1") == "transcript one"


def test_save_again_replaces(store):
    save_session(store, "s1", "old")
    save_session(store, "s1", "new")
    assert get_session(store, "s1") == "new"
    count = store.execute("SELECT COUNT(*) FROM sessions WHERE session_id = ?", ("s1",)).fetchone()[0]
    assert count == 1


def test_saved_at_is_set(store):
    save_session(store, "s1", "x")
    saved_at = store.execute("SELECT saved_at FROM sessions WHERE session_id = ?", ("s1",)).fetchone()[0]
    assert saved_at and saved_at[:2] == "20"


def test_missing_session_is_none(store):
    assert get_session(store, "nope") is None


def test_large_transcript_roundtrip(store):
    big = ('{"type":"assistant","text":"' + "x" * 1000 + '"}\n') * 6000  # ~6 MB
    save_session(store, "big", big)
    assert get_session(store, "big") == big


def test_sql_injection_safe(store):
    sid = "x'); DROP TABLE sessions; --"
    save_session(store, sid, "t")
    assert get_session(store, sid) == "t"


def test_db_path_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCOMMIT_DB", str(tmp_path / "custom.db"))
    assert Path(db_path(tmp_path)) == tmp_path / "custom.db"


def test_db_path_repo_root(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTCOMMIT_DB", raising=False)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    sub = tmp_path / "src" / "pkg"
    sub.mkdir(parents=True)
    got = Path(db_path(sub)).resolve()
    assert got == (tmp_path / ".agentcommit" / "provenance.db").resolve()


def test_db_path_outside_repo(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTCOMMIT_DB", raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    got = Path(db_path(tmp_path)).resolve()
    assert got == (tmp_path / ".agentcommit" / "provenance.db").resolve()
