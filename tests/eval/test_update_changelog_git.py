"""The daily changelog job against a real git clone with a local remote (#750).

Only ``gh`` and ``uv`` are fakes, found on PATH, so branches, commits and pushes are real.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "eval" / "cognitive" / "update_changelog.py"
STAMP = "2026-01-02"
BRANCH = f"chore/changelog-{STAMP}"

CHANGELOG = (
    f"## v0.45.0 ({STAMP})\n- #10: Feat: add the quick brown fox ($0.50)\nTotal: 1 PRs, $0.50\n"
)

# Runs the clone's own copy of the script, on a fixed day.
RUNNER = f"""
import datetime, runpy, sys

class Day(datetime.date):
    @classmethod
    def today(cls):
        return cls.fromisoformat("{STAMP}")

datetime.date = Day
sys.argv = ["update_changelog.py", "daily", "--repo", "Example-Org/patina"]
runpy.run_path("eval/cognitive/update_changelog.py", run_name="__main__")
"""

FAKE_GH = """#!{python}
import json, os, subprocess, sys

path = os.environ["FAKE_GH_STATE"]
state = json.load(open(path))
args = sys.argv[1:]

def opt(name):
    return args[args.index(name) + 1]

def finish(code, out=""):
    json.dump(state, open(path, "w"))
    print(out)
    sys.exit(code)

if " ".join(args[:2]) in state["fail"] or (args[1] == "list" and opt("--state") in state["fail"]):
    print("gh: something went wrong", file=sys.stderr)
    finish(1)
if args[1] == "list":
    finish(0, json.dumps(state[opt("--state")]))
if args[1] == "create":
    current = subprocess.check_output(["git", "branch", "--show-current"], text=True).strip()
    head = opt("--head") if "--head" in args else current
    ref = ["git", "--git-dir", state["origin"], "rev-parse", "--verify", "refs/heads/" + head]
    if subprocess.run(ref, capture_output=True).returncode:
        finish(1)
    state["open"].append({{"number": 99, "headRefName": head, "title": opt("--title")}})
    finish(0, "https://github.com/Example-Org/patina/pull/99")
if args[1] == "edit":
    state["open"][0]["title"] = opt("--title")
    finish(0)
sys.exit("unexpected gh call: " + " ".join(args))
"""

FAKE_UV = """#!{python}
import os, re, sys

if os.environ.get("FAKE_UV_FAIL"):
    sys.exit("uv: no solution found")
version = re.search('version = "(.+?)"', open("pyproject.toml").read()).group(1)
open("uv.lock", "w").write(f'name = "patina"\\nversion = "{{version}}"\\n')
"""


class Job:
    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        self.clone = tmp_path / "clone"
        self.other = tmp_path / "other"
        self.state = tmp_path / "gh.json"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, source in (("gh", FAKE_GH), ("uv", FAKE_UV)):
            tool = bin_dir / name
            tool.write_text(source.format(python=sys.executable))
            tool.chmod(0o755)
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_STATE": str(self.state),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Jordan Example",
            "GIT_AUTHOR_EMAIL": "jordan@example.com",
            "GIT_COMMITTER_NAME": "Jordan Example",
            "GIT_COMMITTER_EMAIL": "jordan@example.com",
        }

        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        subprocess.run(["git", "clone", "-q", self.origin, self.other], check=True, env=self.env)
        cognitive = self.other / "eval" / "cognitive"
        cognitive.mkdir(parents=True)
        shutil.copy(SCRIPT, cognitive)
        (cognitive / "CHANGELOG.md").write_text(CHANGELOG)
        (self.other / "pyproject.toml").write_text(
            '[project]\nname = "patina"\nversion = "0.45.0"\n'
        )
        (self.other / "uv.lock").write_text('name = "patina"\nversion = "0.45.0"\n')
        (self.other / "README.md").write_text("git+https://example.com/patina.git@v0.45.0\n")
        self.git("checkout", "-q", "-B", "main", at=self.other)
        self.push_to_main("start")
        subprocess.run(["git", "clone", "-q", self.origin, self.clone], check=True, env=self.env)
        self.set_gh(merged=[(11, "feat: add a “lazy dog” — über filter")])

    def git(self, *args: str, at: Path | None = None) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=at or self.clone,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def push_to_main(self, message: str) -> None:
        self.git("add", "-A", at=self.other)
        self.git("commit", "-q", "--allow-empty", "-m", message, at=self.other)
        self.git("push", "-q", "origin", "main", at=self.other)

    def set_gh(self, *, merged: list[tuple[int, str]] | None = None, fail: tuple = ()) -> None:
        state = {"open": [], "merged": []}
        if self.state.exists():
            state = json.loads(self.state.read_text())
        if merged is not None:
            state["merged"] = [
                {"number": n, "title": t, "body": "- Cost: $1.00", "mergedAt": f"{STAMP}T09:00:00Z"}
                for n, t in merged
            ]
        state |= {"fail": list(fail), "origin": str(self.origin)}
        self.state.write_text(json.dumps(state))

    def open_prs(self) -> list[dict]:
        return json.loads(self.state.read_text())["open"]

    def run(self, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", RUNNER],
            cwd=self.clone,
            env={**self.env, **env},
            capture_output=True,
            text=True,
        )

    def branches(self) -> list[str]:
        """Changelog branches on origin."""
        out = self.git(
            "for-each-ref", "--format=%(refname:short)", "refs/heads/chore", at=self.origin
        )
        return out.split()

    def local_branches(self) -> list[str]:
        return self.git("for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def changelog(self, branch: str) -> str:
        return self.git("show", f"{branch}:eval/cognitive/CHANGELOG.md", at=self.origin)

    def hook(self, repo: Path, name: str) -> Path:
        path = repo / "hooks" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\nexit 1\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def assert_clean_main(self) -> None:
        assert self.git("branch", "--show-current") == "main"
        assert self.git("status", "--porcelain") == ""
        assert self.git("rev-parse", "main") == self.git("rev-parse", "main", at=self.origin)

    def assert_failed_cleanly(self, result: subprocess.CompletedProcess, reason: str) -> None:
        assert result.returncode == 1
        assert reason in result.stderr
        assert "Traceback" not in result.stderr
        assert "Created PR" not in result.stdout
        assert self.open_prs() == []
        self.assert_clean_main()


@pytest.fixture()
def job(tmp_path: Path) -> Job:
    return Job(tmp_path)


def test_first_release_of_a_day_uses_the_plain_branch_name(job: Job) -> None:
    result = job.run()

    assert result.returncode == 0, result.stderr
    assert "Created PR: chore: update changelog and version (v0.46.0)" in result.stdout
    assert [pr["headRefName"] for pr in job.open_prs()] == [BRANCH]
    assert "- #11: Feat: add a “lazy dog” — über filter ($1.00)" in job.changelog(BRANCH)
    files = job.git("diff", "--name-only", "main", BRANCH, at=job.origin).split()
    assert sorted(files) == [
        "README.md",
        "eval/cognitive/CHANGELOG.md",
        "pyproject.toml",
        "uv.lock",
    ]
    job.assert_clean_main()


@pytest.mark.parametrize("where", ["local", "remote", "both"])
def test_second_release_of_a_day_gets_its_own_branch(job: Job, where: str) -> None:
    if where != "remote":
        job.git("branch", BRANCH)
    if where != "local":
        job.git("push", "-q", "origin", f"main:refs/heads/{BRANCH}", at=job.other)
    before = job.branches()

    result = job.run()

    assert result.returncode == 0, result.stderr
    assert [pr["headRefName"] for pr in job.open_prs()] == [f"{BRANCH}-2"]
    assert job.branches() == [*before, f"{BRANCH}-2"]
    assert job.changelog(f"{BRANCH}-2").startswith("## v0.46.0")
    job.assert_clean_main()

    # The job starts with a pull, which must work after main has moved on.
    job.push_to_main("another change")
    job.git("pull", "-q", "--ff-only", "origin", "main")


def test_third_release_skips_every_taken_name(job: Job) -> None:
    job.git("branch", BRANCH)
    job.git("push", "-q", "origin", f"main:refs/heads/{BRANCH}-2", at=job.other)

    assert job.run().returncode == 0
    assert [pr["headRefName"] for pr in job.open_prs()] == [f"{BRANCH}-3"]


def test_failed_checkout(job: Job) -> None:
    job.git("branch", "chore")  # leaves no room for chore/changelog-*
    job.assert_failed_cleanly(job.run(), "git checkout -b")
    assert job.local_branches() == ["chore", "main"]


def test_failed_commit(job: Job) -> None:
    job.hook(job.clone / ".git", "pre-commit")
    job.assert_failed_cleanly(job.run(), "git commit")
    assert job.local_branches() == ["main"]


def test_failed_push(job: Job) -> None:
    job.hook(job.origin, "pre-receive")
    job.assert_failed_cleanly(job.run(), "git push -u origin")
    assert job.local_branches() == ["main"]
    assert job.branches() == []


def test_failed_run_leaves_no_new_archive_file(job: Job) -> None:
    old = "## v0.1.0 (2025-01-02)\n- #1: Feat: start ($0.10)\nTotal: 1 PRs, $0.10\n"
    (job.other / "eval/cognitive/CHANGELOG.md").write_text(CHANGELOG + "\n" + old)
    job.push_to_main("an old block")
    job.git("pull", "-q", "--ff-only", "origin", "main")
    hook = job.hook(job.clone / ".git", "pre-commit")

    job.assert_failed_cleanly(job.run(), "git commit")

    hook.unlink()
    assert job.run().returncode == 0
    archive = job.git("show", f"{BRANCH}:eval/cognitive/changelog-archive.md", at=job.origin)
    assert "- #1: Feat: start" in archive
    assert "- #1:" not in job.changelog(BRANCH)


def test_failed_lock_does_not_bump_twice(job: Job) -> None:
    job.assert_failed_cleanly(job.run(FAKE_UV_FAIL="1"), "uv lock")

    assert job.run().returncode == 0
    assert job.changelog(BRANCH).startswith("## v0.46.0")


def test_failed_pr_create_is_retried_without_leftovers(job: Job) -> None:
    job.set_gh(fail=("pr create",))
    for _ in range(3):
        job.assert_failed_cleanly(job.run(), "gh pr create")
        assert job.branches() == []
        assert job.local_branches() == ["main"]

    # Another PR is merged before gh works again.
    job.set_gh(merged=[(11, "feat: add a lazy dog filter"), (12, "fix: calm the fox")])
    result = job.run()

    assert result.returncode == 0, result.stderr
    assert [pr["headRefName"] for pr in job.open_prs()] == [BRANCH]
    text = job.changelog(BRANCH)
    assert [text.count(f"- #{n}:") for n in (10, 11, 12)] == [1, 1, 1]
    job.assert_clean_main()


def test_pr_is_opened_when_a_failed_branch_could_not_be_deleted(job: Job) -> None:
    job.set_gh(fail=("pr create",))
    job.git("config", "receive.denyDeletes", "true", at=job.origin)
    job.assert_failed_cleanly(job.run(), "gh pr create")
    assert job.branches() == [BRANCH]

    job.set_gh()
    assert job.run().returncode == 0
    assert [pr["headRefName"] for pr in job.open_prs()] == [f"{BRANCH}-2"]
    assert job.changelog(f"{BRANCH}-2").count("- #11:") == 1


def test_failed_lookup_does_not_open_a_second_pr(job: Job) -> None:
    assert job.run().returncode == 0
    job.set_gh(merged=[(11, "feat: a"), (12, "fix: calm the fox")], fail=("open",))

    result = job.run()

    assert result.returncode == 1
    assert "could not look up the open changelog PR" in result.stderr
    assert len(job.open_prs()) == 1
    assert job.branches() == [BRANCH]
    job.assert_clean_main()


def test_late_merge_is_added_to_the_open_pr(job: Job) -> None:
    job.git("branch", BRANCH)
    assert job.run().returncode == 0
    job.set_gh(merged=[(11, "feat: add a lazy dog filter"), (12, "fix: calm the fox")])

    result = job.run()

    assert result.returncode == 0, result.stderr
    assert "Updated PR #99" in result.stdout
    assert job.branches() == [f"{BRANCH}-2"]
    assert "Total: 2 PRs, $2.00" in job.changelog(f"{BRANCH}-2")
    job.assert_clean_main()


@pytest.mark.parametrize("step", ["edit", "commit", "push"])
def test_failed_late_merge_is_added_by_the_next_run(job: Job, step: str) -> None:
    job.set_gh(merged=[(11, "fix: calm the fox")])
    assert job.run().returncode == 0
    late = [(11, "fix: calm the fox"), (12, "feat: add a lazy dog filter")]
    job.set_gh(merged=late, fail=("pr edit",) if step == "edit" else ())
    hook = None
    if step == "commit":
        hook = job.hook(job.clone / ".git", "pre-commit")
    elif step == "push":
        hook = job.hook(job.origin, "pre-receive")

    result = job.run()

    assert result.returncode == 1
    assert "Updated PR" not in result.stdout
    assert "#12" not in job.changelog(BRANCH)
    job.assert_clean_main()

    if hook:
        hook.unlink()
    job.set_gh()
    result = job.run()

    assert result.returncode == 0, result.stderr
    text = job.changelog(BRANCH)
    assert text.startswith("## v0.46.0")
    assert [text.count(f"- #{n}:") for n in (10, 11, 12)] == [1, 1, 1]
    assert [pr["title"] for pr in job.open_prs()] == [
        "chore: update changelog and version (v0.46.0)"
    ]
    job.assert_clean_main()
