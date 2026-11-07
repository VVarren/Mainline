import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _pyproject():
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_version():
    import agentcommit

    assert agentcommit.__version__ == "0.1.0"


def test_pyproject_metadata():
    data = _pyproject()
    project = data["project"]
    assert project["name"] == "agentcommit"
    assert project["requires-python"].replace(" ", "") == ">=3.11"
    assert project["scripts"]["why"] == "agentcommit.why:main"


def test_pytest_is_dev_dependency():
    data = _pyproject()
    groups = data.get("dependency-groups", {}).get("dev", [])
    assert any(str(dep).startswith("pytest") for dep in groups)


def test_why_main_prints_usage(capsys):
    from agentcommit import why

    code = why.main([])
    assert code in (0, None)
    out = capsys.readouterr().out
    assert "why <file>:<line>" in out


def _why_script():
    bindir = Path(sys.executable).parent
    for name in ("why", "why.exe"):
        p = bindir / name
        if p.exists():
            return str(p)
    raise AssertionError("console script 'why' not installed in this environment")


def test_why_help_console_script():
    result = subprocess.run([_why_script(), "--help"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "why" in result.stdout


def test_why_no_args_console_script():
    result = subprocess.run([_why_script()], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_readme_exists():
    readme = ROOT / "README.md"
    assert readme.exists()
    assert len(readme.read_text().strip()) > 50
