import math

import pytest

from agentcommit import cli
from agentcommit.simulate import simulate

KEYS = {"batch_size", "ci_runs", "merged", "rejected", "flaky", "total_minutes", "changes_per_hour"}


@pytest.mark.parametrize("changes,batch", [(100, 1), (100, 8), (10, 3), (7, 16)])
def test_no_bad_no_flake(changes, batch):
    r = simulate(changes, batch, bad_rate=0.0, flake_rate=0.0, seed=0, ci_minutes=10)
    assert set(r) == KEYS
    assert r["batch_size"] == batch
    assert r["ci_runs"] == math.ceil(changes / batch)
    assert r["merged"] == changes and r["rejected"] == 0 and r["flaky"] == 0
    assert r["total_minutes"] == r["ci_runs"] * 10
    assert r["changes_per_hour"] == pytest.approx(changes / (r["total_minutes"] / 60))


def test_all_bad_batch_one():
    r = simulate(5, 1, bad_rate=1.0, flake_rate=0.0, seed=0)
    assert r["rejected"] == 5 and r["merged"] == 0
    assert r["ci_runs"] == 10          # each item: one run + one retry
    assert r["changes_per_hour"] == 0.0


def test_counts_add_up():
    r = simulate(200, 8, bad_rate=0.1, flake_rate=0.05, seed=3)
    assert r["merged"] + r["rejected"] == 200
    assert r["flaky"] <= r["merged"]


def test_deterministic():
    a = simulate(100, 4, bad_rate=0.1, flake_rate=0.05, seed=11)
    b = simulate(100, 4, bad_rate=0.1, flake_rate=0.05, seed=11)
    assert a == b


def test_same_bad_set_across_batch_sizes():
    # bad items are drawn first, so every batch size sees the same bad changes
    rejected = {simulate(64, b, bad_rate=0.1, flake_rate=0.0, seed=5)["rejected"] for b in (1, 2, 4, 8, 16)}
    assert len(rejected) == 1


def test_batching_saves_runs_when_few_bad():
    one = simulate(100, 1, bad_rate=0.02, flake_rate=0.0, seed=1)
    eight = simulate(100, 8, bad_rate=0.02, flake_rate=0.0, seed=1)
    assert eight["ci_runs"] < one["ci_runs"]


@pytest.mark.parametrize("kw", [
    dict(changes=0), dict(changes=1.5), dict(batch_size=0), dict(batch_size=True),
    dict(bad_rate=-0.1), dict(bad_rate=1.1), dict(flake_rate=2), dict(ci_minutes=0),
])
def test_bad_input(kw):
    args = dict(changes=10, batch_size=2, bad_rate=0.1, flake_rate=0.0, seed=0, ci_minutes=10)
    args.update(kw)
    with pytest.raises(ValueError):
        simulate(**args)


# --- CLI ---

def run(capsys, *argv):
    code = cli.main(["queue", "simulate", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_table_matches_simulate(capsys):
    code, out, err = run(capsys, "--changes", "50", "--batch-sizes", "1,4,8",
                         "--bad-rate", "0.1", "--flake-rate", "0.02", "--seed", "7", "--ci-minutes", "5")
    assert code == 0 and err == ""
    lines = out.strip().splitlines()
    assert lines[0].split() == ["batch", "ci_runs", "merged", "rejected", "flaky", "minutes", "changes/hour"]
    assert len(lines) == 4
    for line, b in zip(lines[1:], (1, 4, 8)):
        cols = line.split()
        r = simulate(50, b, bad_rate=0.1, flake_rate=0.02, seed=7, ci_minutes=5)
        assert int(cols[0]) == b
        assert int(cols[1]) == r["ci_runs"]
        assert int(cols[2]) == r["merged"]
        assert int(cols[3]) == r["rejected"]
        assert int(cols[4]) == r["flaky"]
        assert float(cols[5]) == r["total_minutes"]
        assert cols[6] == f"{r['changes_per_hour']:.1f}"


def test_cli_defaults(capsys):
    code, out, _ = run(capsys)
    assert code == 0
    lines = out.strip().splitlines()
    assert [int(l.split()[0]) for l in lines[1:]] == [1, 2, 4, 8, 16]
    r = simulate(100, 8, bad_rate=0.05, flake_rate=0.01, seed=0, ci_minutes=10)
    assert int(lines[4].split()[1]) == r["ci_runs"]


def test_cli_deterministic(capsys):
    _, a, _ = run(capsys, "--seed", "3")
    _, b, _ = run(capsys, "--seed", "3")
    assert a == b


@pytest.mark.parametrize("args", [
    ["--batch-sizes", "0"], ["--batch-sizes", "x"], ["--batch-sizes", ""], ["--batch-sizes", "2,,4"],
    ["--bad-rate", "1.5"], ["--flake-rate", "-0.1"], ["--changes", "0"], ["--ci-minutes", "0"],
])
def test_cli_errors(capsys, args):
    code, out, err = run(capsys, *args)
    assert code == 1
    assert out == ""
    assert err.startswith("agentcommit: ")
