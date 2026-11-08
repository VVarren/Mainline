import pytest

from agentcommit.risk import RiskConfig, RiskResult, matches, score


@pytest.mark.parametrize("path,pattern,ok", [
    ("auth/x.py", "auth/", True),
    ("src/auth/x.py", "auth/", True),
    ("src/author.py", "auth/", False),
    ("src/oauth/x.py", "auth/", False),
    (".github/workflows/ci.yml", ".github/workflows/", True),
    ("x/.github/workflows/ci.yml", ".github/workflows/", True),
    (".github/other/ci.yml", ".github/workflows/", False),
    ("Dockerfile", "Dockerfile", True),
    ("deploy/Dockerfile", "Dockerfile", True),
    ("deploy/Dockerfile.dev", "Dockerfile", False),
    ("auth", "auth/", False),
])
def test_matches(path, pattern, ok):
    assert matches(path, pattern) is ok


def test_nothing_risky():
    r = score([("src/app.py", 3, 1), ("tests/test_app.py", 5, 0)])
    assert r == RiskResult(0, [])


def test_sensitive_paths():
    r = score([("src/auth/login.py", 1, 0), ("tests/test_login.py", 1, 0), ("billing/pay.py", 1, 0)])
    assert r.score == 30
    assert r.reasons == ["touches sensitive path: src/auth/login.py",
                         "touches sensitive path: billing/pay.py"]


@pytest.mark.parametrize("lines,points", [(100, 0), (101, 5), (300, 5), (301, 15), (1000, 15), (1001, 25)])
def test_size(lines, points):
    r = score([("docs/x.md", lines, 0)])
    assert r.score == points
    if points:
        assert r.reasons == [f"large change: {lines} lines"]


def test_size_counts_added_and_removed():
    assert score([("docs/x.md", 60, 50)]).reasons == ["large change: 110 lines"]


@pytest.mark.parametrize("count,points", [(10, 0), (11, 5), (20, 5), (21, 10)])
def test_many_files(count, points):
    files = [(f"docs/f{i}.md", 0, 0) for i in range(count)]
    r = score(files)
    assert r.score == points
    if points:
        assert r.reasons == [f"many files: {count}"]


def test_code_without_tests():
    r = score([("src/app.py", 1, 0)])
    assert r == RiskResult(15, ["code changed without test changes"])


@pytest.mark.parametrize("test_path", [
    "tests/test_x.py", "test/x.py", "src/test_x.py", "src/x_test.go", "web/x.test.js", "web/x.spec.ts",
])
def test_test_file_kinds(test_path):
    assert score([("src/app.py", 1, 0), (test_path, 1, 0)]).score == 0


@pytest.mark.parametrize("doc", ["README.md", "docs/guide.html", "notes.txt", "a/b.rst"])
def test_docs_only_never_no_tests(doc):
    assert score([(doc, 1, 0)]).reasons == []


def test_tests_trailers():
    files = [("docs/a.md", 1, 0)]
    assert score(files, tests_trailers=["passed", "failed"]) == RiskResult(20, ["agent reported tests failed"])
    assert score(files, tests_trailers=["not_run"]) == RiskResult(10, ["agent reported tests not run"])
    assert score(files, tests_trailers=["failed", "not_run"]).score == 20
    assert score(files, tests_trailers=["passed"]).score == 0


def test_queue_history():
    files = [("docs/a.md", 1, 0)]
    assert score(files, queue_status="rejected") == RiskResult(15, ["previously rejected by the merge queue"])
    assert score(files, queue_status="reverted") == RiskResult(25, ["previously reverted from main"])
    assert score(files, queue_status="merged").score == 0


def test_overlap():
    r = score([("docs/a.md", 1, 0)], overlapping_branches=["agent/x", "agent/y"])
    assert r == RiskResult(10, ["overlaps with other agent branches: agent/x, agent/y"])


def test_reason_order_and_cap():
    files = [("src/auth/a.py", 900, 200)] + [(f"src/f{i}.py", 0, 0) for i in range(25)]
    r = score(files, tests_trailers=["failed"], queue_status="reverted", overlapping_branches=["agent/x"])
    assert r.score == 100
    assert r.reasons == [
        "touches sensitive path: src/auth/a.py",
        "large change: 1100 lines",
        "many files: 26",
        "code changed without test changes",
        "agent reported tests failed",
        "previously reverted from main",
        "overlaps with other agent branches: agent/x",
    ]


def test_custom_config():
    cfg = RiskConfig(sensitive_patterns=("payments/",), sensitive_points=50, no_tests_points=0)
    assert score([("src/auth/a.py", 1, 0)], config=cfg).score == 0
    r = score([("payments/a.py", 1, 0)], config=cfg)
    assert r.score == 50 and r.reasons[0] == "touches sensitive path: payments/a.py"


def test_empty_files():
    assert score([]) == RiskResult(0, [])
