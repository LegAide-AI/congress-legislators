"""Tests for run_raiden_roster_sync.sh. `gh` and `uv` are stubs and git may only use local files, so nothing is sent."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("run_raiden_roster_sync.sh")
PULL_REQUEST = "https://github.test/pull/1"
QUIET = {"changed": False, "merge_blockers": [], "members_without_bioguide": ["Sen. New Member (SC)"]}
MERGED = {"changed": True, "merge_blockers": [], "members_without_bioguide": ["Sen. New Member (SC)"]}
BLOCKED = MERGED | {"merge_blockers": [f"reason {n}" for n in range(1, 8)]}

GH = """\
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["GH_CALLS"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[:2] == os.environ.get("GH_FAILS", "").split():
    sys.exit("gh: could not connect")
git = lambda *a: subprocess.run(["git", *a], check=True, text=True, capture_output=True).stdout.split()
if args[:2] == ["issue", "list"]:
    print(os.environ.get("OPEN_ISSUE", ""))
elif args[:2] == ["pr", "create"]:
    print(os.environ["PULL_REQUEST"])
elif args[:2] == ["pr", "view"]:
    print(json.dumps({
        "state": "OPEN", "baseRefName": "main", "headRefOid": git("rev-parse", "HEAD")[0],
        "headRefName": git("for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin/legaide")[0],
        "files": [{"path": p} for p in git("diff", "--name-only", "origin/main", "HEAD")]}))
"""

UV = """\
import os, sys
args = sys.argv[1:]
if args[:2] == ["python", "find"]:
    print(os.environ.get("LOCK_PYTHON", sys.executable))
elif "pytest" in args:
    sys.exit(int(os.environ.get("TESTS_EXIT", "0")))
else:
    if os.environ.get("SYNC_ERROR"):
        sys.exit("Installed 1 package\\n" + os.environ["SYNC_ERROR"])
    open("roster.yaml", "a").write("new\\n")
    open(args[args.index("--body-file") + 1], "w").write("body")
    print(os.environ["REPORT"])
"""


@pytest.fixture
def job(tmp_path):
    """Run the real script against local stand-ins and return its result with the `gh` calls it made."""
    stubs, seed, home, calls = tmp_path / "stubs", tmp_path / "seed", tmp_path / "home", tmp_path / "calls"
    for folder in (stubs, seed, home):
        folder.mkdir()
    for name, body in (("gh", GH), ("uv", UV)):
        (stubs / name).write_text(f"#!{sys.executable}\n{body}")
        (stubs / name).chmod(0o755)
    identity = {f"GIT_{who}_{what}": "t@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    env = {
        "PATH": os.environ["PATH"], "TMPDIR": str(tmp_path), "GH_CALLS": str(calls), "PULL_REQUEST": PULL_REQUEST,
        "LEGAIDE_ROSTER_PATH_PREFIX": str(stubs), "LEGAIDE_ROSTER_HOME": str(home),
        # Send both GitHub remotes to local copies and refuse every network protocol.
        "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": f"url.{tmp_path}/fork.git.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/LegAide-AI/congress-legislators.git",
        "GIT_CONFIG_KEY_1": f"url.{tmp_path}/fork.git.insteadOf",
        "GIT_CONFIG_VALUE_1": "https://github.com/unitedstates/congress-legislators.git",
    } | identity
    (seed / "roster.yaml").write_text("old\n")
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "base"],
                 ["clone", "-q", "--bare", ".", str(tmp_path / "fork.git")]):
        subprocess.run(["git", *args], cwd=seed, env=env, check=True)

    def run(**overrides: str):
        done = subprocess.run(["bash", str(SCRIPT)], cwd=tmp_path, env=env | overrides, text=True, capture_output=True,
                              timeout=300)
        made = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        assert not list(tmp_path.glob("congress-roster-sync.*")), "the scratch clone was left behind"
        return done, made

    return run


def alerts(calls: list[list[str]]) -> list[list[str]]:
    return [call for call in calls if call[0] == "issue" and call[1] != "list"]


def body(call: list[str]) -> str:
    return call[call.index("--body") + 1]


def test_a_blocked_run_reports_once_with_its_reasons_and_the_members_without_ids(job) -> None:
    done, calls = job(REPORT=json.dumps(BLOCKED))

    assert done.returncode == 0, done.stderr
    [alert] = alerts(calls)
    assert alert[:4] == ["issue", "create", "--repo", "LegAide-AI/catalog"]
    assert PULL_REQUEST in body(alert)
    assert "Why it is waiting (7):\n- reason 1\n" in body(alert) and "- and 2 more" in body(alert)
    assert "whom the app skips (1): Sen. New Member (SC)" in body(alert)
    assert ["pr", "merge"] not in [call[:2] for call in calls]


def test_a_failed_sync_reports_once_with_its_error(job) -> None:
    done, calls = job(SYNC_ERROR="congress-legislators sync failed: upstream merge conflicted")

    assert done.returncode == 1
    [alert] = alerts(calls)
    assert "failed on Raiden" in body(alert) and "while merging upstream and scraping committees" in body(alert)
    assert "Error: congress-legislators sync failed: upstream merge conflicted\n" in body(alert)
    assert "congress-legislators sync failed: upstream merge conflicted" in done.stderr


def test_a_run_that_fails_before_it_starts_still_reports(job, tmp_path) -> None:
    (tmp_path / "file").write_text("")
    done, calls = job(LEGAIDE_ROSTER_STATE_DIR=str(tmp_path / "file" / "state"))

    assert done.returncode != 0
    [alert] = alerts(calls)
    assert "while starting." in body(alert)


def test_a_run_skipped_because_another_holds_the_lock_reports_nothing(job, tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    with (state / "run.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done, calls = job(LEGAIDE_ROSTER_STATE_DIR=str(state))

    assert done.returncode == 0
    assert "Another congress-roster-sync run is active" in done.stderr
    assert not calls


@pytest.mark.parametrize(("helper", "status", "error"), [
    ("#!/bin/sh\necho 'dyld: missing library' >&2\nexit 75\n", 75, "dyld: missing library"),
    ("#!/bin/sh\nexit 75\n", 75, ""),
    ("#!/bin/sh\necho held\nexit 75\n", 75, "held"),
    ("#!/bin/sh\nexit 0\n", 0, ""),
    (None, 127, "No such file or directory"),
])
def test_a_broken_lock_helper_is_a_failure_and_not_another_run(job, tmp_path, helper, status, error) -> None:
    python = tmp_path / "python"
    if helper:
        python.write_text(helper)
        python.chmod(0o755)
    done, calls = job(LOCK_PYTHON=str(python))

    assert done.returncode == 1
    assert "Another congress-roster-sync run is active" not in done.stderr and error in done.stderr
    [alert] = alerts(calls)
    assert "while taking the run lock" in body(alert)
    assert f"Error: the lock helper exited {status}: " in body(alert) and error in body(alert)


def test_a_run_that_fails_its_own_tests_reports_on_the_open_issue(job) -> None:
    done, calls = job(TESTS_EXIT="1", OPEN_ISSUE="7")

    assert done.returncode == 1
    [alert] = alerts(calls)
    assert alert[:3] == ["issue", "comment", "7"]
    assert "while testing the sync script" in body(alert)


@pytest.mark.parametrize(("report", "merges"), [(QUIET, 0), (MERGED, 1)])
def test_a_quiet_or_merged_run_reports_nothing(job, report, merges) -> None:
    done, calls = job(REPORT=json.dumps(report))

    assert done.returncode == 0, done.stderr
    assert not [call for call in calls if call[0] in ("issue", "label")]
    assert [call[:2] for call in calls].count(["pr", "merge"]) == merges


@pytest.mark.parametrize("report", [
    {"changed": True}, {"changed": True, "merge_blockers": None}, {"changed": True, "merge_blockers": "reason"}])
def test_a_report_without_a_blocker_list_is_never_merged(job, report) -> None:
    done, calls = job(REPORT=json.dumps(report))

    assert done.returncode == 1
    assert "pr" not in [call[0] for call in calls]
    [alert] = alerts(calls)
    assert "Error: the sync report has no merge_blockers list\n" in body(alert)


def test_a_merge_that_fails_is_reported_as_a_failure(job) -> None:
    done, calls = job(REPORT=json.dumps(MERGED), GH_FAILS="pr merge")

    assert done.returncode == 1
    assert "Merged upstream-only sync" not in done.stdout
    [alert] = alerts(calls)
    assert "failed on Raiden" in body(alert) and "while merging the pull request" in body(alert)
    assert f"Pull request: {PULL_REQUEST}\n" in body(alert)


def test_a_report_that_cannot_be_sent_leaves_a_message_and_a_failure(job) -> None:
    done, calls = job(GH_FAILS="issue list", SYNC_ERROR="boom")

    assert done.returncode == 1
    assert not alerts(calls)
    assert "Could not report this run on LegAide-AI/catalog" in done.stderr and "Error: boom" in done.stderr


def test_a_blocked_run_whose_report_cannot_be_sent_fails(job) -> None:
    done, calls = job(REPORT=json.dumps(BLOCKED), GH_FAILS="issue create")

    assert done.returncode == 1
    assert len(alerts(calls)) == 1
    assert "Could not report this run on LegAide-AI/catalog" in done.stderr and PULL_REQUEST in done.stderr
