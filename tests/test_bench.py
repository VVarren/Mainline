import subprocess

import pytest

from agentcommit import cli
from agentcommit.bench import compare, make_repo


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("repos")
    make_repo(root / "big.git", files=60, dirs=6, size=500, seed=1)
    return root


def test_make_repo_layout(repo):
    bare = repo / "big.git"
    names = git(bare, "ls-tree", "-r", "--name-only", "main").split()
    assert len(names) == 60
    assert "d00/f0000.txt" in names and "d05/f0059.txt" in names
    assert "d01/f0001.txt" in names
    sizes = [int(line.split()[3]) for line in git(bare, "ls-tree", "-r", "-l", "main").splitlines()]
    assert set(sizes) == {500}
    content = git(bare, "show", "main:d00/f0000.txt")
    assert len(content) == 500 and all(c in "0123456789abcdef" for c in content)


def test_make_repo_deterministic(tmp_path):
    a = make_repo(tmp_path / "a.git", files=5, dirs=2, size=50, seed=7)
    b = make_repo(tmp_path / "b.git", files=5, dirs=2, size=50, seed=7)
    assert git(a, "rev-parse", "main^{tree}") == git(b, "rev-parse", "main^{tree}")
    c = make_repo(tmp_path / "c.git", files=5, dirs=2, size=50, seed=8)
    assert git(a, "rev-parse", "main^{tree}") != git(c, "rev-parse", "main^{tree}")


def test_make_repo_refuses_existing(tmp_path):
    (tmp_path / "x.git").mkdir()
    with pytest.raises((FileExistsError, ValueError)):
        make_repo(tmp_path / "x.git", files=1)


def test_compare(repo):
    r = compare(repo / "big.git", "main", ["d00/f0000.txt", "d03/f0003.txt"])
    assert set(r) == {"clone", "lazy", "repo_bytes"}
    assert r["repo_bytes"] == 60 * 500
    assert set(r["clone"]) == {"seconds", "bytes_on_disk"}
    assert r["clone"]["bytes_on_disk"] >= r["repo_bytes"]
    lazy = r["lazy"]
    assert set(lazy) == {"first_file_seconds", "all_files_seconds", "objects_fetched", "bytes_fetched"}
    assert lazy["bytes_fetched"] == 2 * 500
    # commit + root tree + two directory trees + two blobs
    assert lazy["objects_fetched"] == 6
    assert lazy["bytes_fetched"] < r["repo_bytes"] / 10
    assert 0 <= lazy["first_file_seconds"] <= lazy["all_files_seconds"]
    assert r["clone"]["seconds"] >= 0


def test_compare_same_dir_twice(repo):
    r = compare(repo / "big.git", "main", ["d00/f0000.txt", "d00/f0006.txt"])
    assert r["lazy"]["objects_fetched"] == 5      # commit + root + d00 + two blobs


def test_compare_errors(repo):
    with pytest.raises(FileNotFoundError, match="nope.txt"):
        compare(repo / "big.git", "main", ["d00/f0000.txt", "nope.txt"])
    with pytest.raises(ValueError):
        compare(repo / "big.git", "main", [])


def test_compare_cleans_up(repo, tmp_path, monkeypatch):
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    compare(repo / "big.git", "main", ["d00/f0000.txt"])
    assert list(tmp_path.iterdir()) == []


# --- CLI ---

def run(capsys, *argv):
    code = cli.main(["bench", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_cli(capsys, repo):
    code, out, err = run(capsys, "--repos-root", str(repo), "--repo", "big",
                         "--file", "d00/f0000.txt", "--file", "d03/f0003.txt")
    assert code == 0, err
    lines = out.strip().splitlines()
    assert lines[0].split() == ["method", "seconds", "bytes", "objects"]
    clone = lines[1].split()
    assert clone[0] == "clone" and clone[3] == "-" and int(clone[2]) >= 30000
    assert len(clone[1].split(".")[1]) == 3
    lazy = lines[2].split()
    assert lazy[0] == "lazy" and int(lazy[2]) == 1000 and int(lazy[3]) == 6
    assert lines[3].split()[0] == "first-file"
    assert lines[4].split() == ["repo-bytes", "30000"]


@pytest.mark.parametrize("args", [
    ["--repo", "nope", "--file", "d00/f0000.txt"],
    ["--repo", "big", "--file", "nope.txt"],
    ["--repo", "big", "--rev", "no-such", "--file", "d00/f0000.txt"],
])
def test_cli_errors(capsys, repo, args):
    code, out, err = run(capsys, "--repos-root", str(repo), *args)
    assert code == 1 and out == "" and err.startswith("agentcommit: ")
