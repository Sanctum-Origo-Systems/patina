from __future__ import annotations

import os
import subprocess
import tomllib
from importlib.metadata import version
from pathlib import Path

PACKAGE_DIR = Path(__file__).parent


def installed_version() -> str:
    return version("patina")


def version_text() -> str:
    """Version and location of the running package, plus the commit in a git checkout."""
    installed = installed_version()
    # Patina's own checkout holds the package at <root>/src/patina. An installed copy has no
    # such pyproject.toml, even when its virtualenv sits inside some other git repo.
    root = PACKAGE_DIR.parent.parent
    project = _read_project(root)
    commit = _short_commit(root) if project.get("name") == "patina" else None
    if commit is None:
        return f"patina {installed}\n{PACKAGE_DIR}"

    text = f"patina {installed} (commit {commit})\n{PACKAGE_DIR}"
    declared = project.get("version")
    if declared and declared != installed:
        text += f"\npyproject.toml says {declared}. Run `uv sync` to update."
    return text


def _read_project(root: Path) -> dict:
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):  # missing, unreadable or malformed
        return {}
    return data.get("project", {})


def _short_commit(root: Path) -> str | None:
    """Short HEAD commit when root is the top of a git checkout, else None."""
    # GIT_DIR and friends (set inside git hooks) would point git at another repo.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-prefix", "--short", "HEAD"],
            capture_output=True,
            env=env,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    # The prefix is empty at the top of a repo; otherwise root is a folder in another repo.
    prefix, _, commit = result.stdout.partition(b"\n")
    if prefix:
        return None
    return commit.decode().strip() or None
