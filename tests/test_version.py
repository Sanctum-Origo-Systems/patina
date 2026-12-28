from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from typer.testing import CliRunner

import patina.version as version_module
from patina.cli import app
from patina.mcp import server

INSTALLED = version("patina")
runner = CliRunner()


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    identity = ["-c", "user.name=Jordan Example", "-c", "user.email=jordan@example.com"]
    result = subprocess.run(
        ["git", *identity, "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_repo(root: Path) -> str:
    """Make root a git repo with one commit; return the short commit."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init")
    _git(root, "commit", "--allow-empty", "-m", "The quick brown fox")
    return _git(root, "rev-parse", "--short", "HEAD")


def _source_tree(root: Path, declared: str = INSTALLED, name: str = "patina") -> Path:
    package = root / "src" / "patina"
    package.mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "{declared}"\n', encoding="utf-8"
    )
    return package


@pytest.fixture
def run_from(monkeypatch):
    """Point the lookup at a package folder and return what `patina version` prints."""

    def _run(package: Path) -> str:
        monkeypatch.setattr(version_module, "PACKAGE_DIR", package)
        result = runner.invoke(app, ["version"])
        assert result.exit_code == 0, result.output
        return result.output

    return _run


def test_all_entry_points_print_the_same(tmp_path, monkeypatch, capsys):
    package = _source_tree(tmp_path / "patina", declared="999.0.0")
    _init_repo(tmp_path / "patina")
    monkeypatch.setattr(version_module, "PACKAGE_DIR", package)

    command = runner.invoke(app, ["version"])
    option = runner.invoke(app, ["--version"])
    monkeypatch.setattr(sys, "argv", ["patina-mcp", "--version"])
    server.main()

    assert command.exit_code == option.exit_code == 0
    assert "uv sync" in command.output
    assert command.output == option.output == capsys.readouterr().out


@pytest.mark.parametrize(
    "args",
    [
        ["-c", "from patina.cli import app; app()", "version"],
        ["-c", "from patina.cli import app; app()", "--version"],
        ["-m", "patina.mcp.server", "--version"],
    ],
    ids=["patina version", "patina --version", "patina-mcp --version"],
)
def test_fresh_process_leaves_home_untouched(tmp_path, args):
    result = subprocess.run(
        [sys.executable, *args],
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    first, path = result.stdout.splitlines()[:2]
    assert first.startswith(f"patina {INSTALLED}")
    assert path == str(version_module.PACKAGE_DIR)
    assert not (tmp_path / ".patina").exists()


def test_checkout_shows_commit(tmp_path, run_from):
    root = tmp_path / "patina"
    package = _source_tree(root)
    commit = _init_repo(root)
    assert run_from(package) == f"patina {INSTALLED} (commit {commit})\n{package}\n"


def test_newer_pyproject_in_non_ascii_path_says_uv_sync(tmp_path, run_from):
    root = tmp_path / "home" / "fox" / "über — patina"
    package = _source_tree(root, declared="999.0.0")
    commit = _init_repo(root)
    assert run_from(package) == (
        f"patina {INSTALLED} (commit {commit})\n"
        f"{package}\n"
        "pyproject.toml says 999.0.0. Run `uv sync` to update.\n"
    )


def test_git_hook_environment_is_ignored(tmp_path, monkeypatch, run_from):
    root = tmp_path / "patina"
    package = _source_tree(root)
    commit = _init_repo(root)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere" / ".git"))
    assert f"(commit {commit})" in run_from(package)


def test_git_missing(tmp_path, monkeypatch, run_from):
    root = tmp_path / "patina"
    package = _source_tree(root, declared="999.0.0")
    _init_repo(root)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert run_from(package) == f"patina {INSTALLED}\n{package}\n"


def test_source_tree_without_git(tmp_path, run_from):
    package = _source_tree(tmp_path / "patina", declared="999.0.0")
    assert run_from(package) == f"patina {INSTALLED}\n{package}\n"


def test_source_tree_inside_another_repo(tmp_path, run_from):
    package = _source_tree(tmp_path / "other" / "vendor" / "patina")
    _init_repo(tmp_path / "other")
    assert run_from(package) == f"patina {INSTALLED}\n{package}\n"


def test_installed_copy_inside_another_repo(tmp_path, run_from):
    root = tmp_path / "other"
    _source_tree(root, name="other")
    _init_repo(root)
    package = root / ".venv" / "lib" / "python3.13" / "site-packages" / "patina"
    package.mkdir(parents=True)
    assert run_from(package) == f"patina {INSTALLED}\n{package}\n"


def test_same_layout_of_another_project(tmp_path, run_from):
    package = _source_tree(tmp_path / "other", name="other")
    _init_repo(tmp_path / "other")
    assert run_from(package) == f"patina {INSTALLED}\n{package}\n"


def test_malformed_pyproject(tmp_path, run_from):
    root = tmp_path / "patina"
    package = _source_tree(root)
    (root / "pyproject.toml").write_text("<<<<<<< HEAD\n")
    assert run_from(package) == f"patina {INSTALLED}\n{package}\n"


def test_mcp_initialize_reports_patina_version(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "patina.mcp.server"],
        env={**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)},
    )

    async def _initialize():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            return await asyncio.wait_for(session.initialize(), timeout=60)

    info = asyncio.run(_initialize()).serverInfo
    assert (info.name, info.version) == ("patina-core", INSTALLED)
