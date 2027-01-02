#!/usr/bin/env python3
"""Prepare LegAide's daily congress-legislators sync, with no model involved.

This replaces Bot Chief's ``bot-chief-congress-legislators-sync`` routine.  It
runs inside a GitHub Actions checkout of the fork's ``main`` with an
``upstream`` remote already fetched, and it leaves every change uncommitted for
the workflow to commit on a branch and propose as a pull request.  LegAide
production reads ``main`` live and unpinned, so nothing here pushes to it.  The
workflow merges the pull request only when ``merge_blockers`` is empty: every
changed file came from the upstream merge, the scraper, or an addendum removal,
and no check on the members, terms or committees below asks for a person.

The steps match the routine:

1. Merge ``upstream/main`` into the local ``main``.
2. Run upstream's committee scraper with its pinned dependencies.
3. Delete every manual addendum key the scraped data has caught up on.
   Downstream applies the membership addendum as a full per-key override, so a
   key upstream has caught up on is no longer patching a gap; it is overriding
   correct data.

It never looks for out-of-date rosters and never adds or corrects addendum
keys; that is separate work a person directs.

Outputs: ``--body-file`` receives the pull request description and the last
stdout line is a JSON report whose ``changed`` field says whether a pull
request is needed.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

MEMBERSHIP_PRIMARY = "committee-membership-current.yaml"
MEMBERSHIP_ADDENDUM = "committee-membership-manual-addendum.yaml"
COMMITTEES_PRIMARY = "committees-current.yaml"
COMMITTEES_ADDENDUM = "committees-current-manual-addendum.yaml"
# The files committee_membership.py rewrites on every run.
SCRAPED = frozenset({MEMBERSHIP_PRIMARY, COMMITTEES_PRIMARY})
LEGISLATORS = "legislators-current.yaml"
# The Congress whose assignments the committee files hold, per chamber. Only a person changes it.
MARKER = "committee-membership-congress.yaml"

# committee_membership.py declares no dependencies, so it runs through uv.
SCRAPER_DEPS = [
    "pyyaml",
    "rtyaml",
    "scrapelib==2.4.1",
    "lxml>=2.2",
    "cssselect",
    "pytz",
]

GIT_TIMEOUT_SECONDS = 300
SCRAPER_TIMEOUT_SECONDS = 900

# Classifications that mean the addendum key is still earning its place.
KEEP = {"missing_upstream", "roster_differs", "titles_differ"}

# GitHub refuses a pull request description over 65,536 characters. Each list but the merge blockers gets a fixed share,
# and the blockers get all the room that is left.
BODY_LIMIT = 60_000
LIST_LIMIT = 5_000
FULL_REPORT = "the full list is in that day's `last-report.json` on Raiden"

# What every term needs before the app can seat its member.
TERM_FIELDS = ("type", "start", "end", "state", "party")


class SyncError(RuntimeError):
    """A technical failure; the run must stop without proposing anything."""


def git(repo: Path, *args: str, check: bool = True) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            text=True,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError(f"git {args[0]} could not run") from exc
    if check and result.returncode:
        raise SyncError(f"git {args[0]} failed: {result.stderr.strip()[:300]}")
    return result.stdout


def merge_upstream(repo: Path) -> tuple[list[str], list[str]]:
    """Merge upstream/main into the checked-out main. Return merged commit subjects and the files whose conflict took
    upstream's side."""
    pending = [
        line
        for line in git(repo, "log", "--oneline", "--no-merges", "HEAD..upstream/main").splitlines()
        if line.strip()
    ]
    merge = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-edit", "upstream/main"],
        text=True,
        capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )
    if merge.returncode:
        conflicted = set(git(repo, "diff", "--name-only", "--diff-filter=U", check=False).split())
        if not conflicted or not conflicted <= SCRAPED | {LEGISLATORS}:
            git(repo, "merge", "--abort", check=False)
            raise SyncError("upstream merge conflicted and was aborted; a person must merge by hand")
        # Upstream clears the committee files when a new Congress begins (2022-12-25, 2025-01-03) while the fork's
        # copies hold its own daily scrape. The scraper rewrites both files next, so upstream's side is taken.
        # It also rewrites most of legislators-current.yaml then, so any local edit there conflicts. Upstream's side
        # is taken whole, and the pull request lists every local edit that drops (see local_edits).
        git(repo, "checkout", "--theirs", "--", *sorted(conflicted))
        git(repo, "add", "--", *sorted(conflicted))
        git(repo, "commit", "--no-edit", "-q")
        return pending, sorted(conflicted)
    return pending, []


def local_edits(repo: Path, base: str, filename: str) -> list[str]:
    """The fork's own edits to ``filename`` at ``base`` as diff lines, each hunk headed by its member's Bioguide ID."""
    diff = git(repo, "-c", "diff.default.xfuncname=^ +(bioguide: .*)$", "diff", "-U0",
               f"upstream/main...{base}", "--", filename)
    return diff[diff.find("@@"):].splitlines()


def scrape(repo: Path) -> None:
    """Run committee_membership.py against clerk.house.gov and senate.gov."""
    uv = shutil.which("uv")
    if not uv:
        raise SyncError("uv is not on PATH, so the committee scraper cannot run")
    argv = [uv, "run", "--no-project"]
    for dep in SCRAPER_DEPS:
        argv += ["--with", dep]
    argv += ["python", "committee_membership.py"]
    try:
        result = subprocess.run(
            argv,
            cwd=repo / "scripts",
            text=True,
            capture_output=True,
            timeout=SCRAPER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("the committee scraper could not run") from exc
    if result.returncode:
        raise SyncError(f"the committee scraper failed: {result.stderr.strip()[-300:]}")


def load_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise SyncError(f"could not parse {path.name}") from exc


def classify(addendum_entry: list[dict], primary_entry: list[dict] | None) -> tuple[str, str]:
    """Say whether one membership addendum key still earns its place.

    `redundant` is the finding that matters: the scraped data already carries
    every title this key overrides, so the override now only freezes a stale
    ordering on top of correct data.
    """
    if primary_entry is None:
        return "missing_upstream", "the committee is absent from the scraped data"
    addendum = {member["bioguide"]: member for member in addendum_entry}
    primary = {member["bioguide"]: member for member in primary_entry}
    if set(addendum) != set(primary):
        return "roster_differs", "the addendum seats a different set of members"
    if any(addendum[b].get("title") != primary[b].get("title") for b in addendum):
        return "titles_differ", "the addendum overrides titles the scraped data still has wrong"
    if any(addendum[b].get("rank") != primary[b].get("rank") for b in addendum):
        return (
            "redundant",
            "the scraped data supplies every title this key overrides and now ranks "
            "members differently, so the key is overriding correct data",
        )
    return "redundant", "the scraped data is identical to this key"


def committee_addendum_status(repo: Path) -> list[dict[str, str]]:
    """Report committees-addendum subcommittees the scraped catalog now carries."""
    primary = load_yaml(repo / COMMITTEES_PRIMARY)
    addendum = load_yaml(repo / COMMITTEES_ADDENDUM)
    known: dict[str, set[str]] = {}
    for committee in primary if isinstance(primary, list) else []:
        thomas_id = committee.get("thomas_id")
        if thomas_id:
            known[thomas_id] = {
                sub.get("thomas_id") for sub in committee.get("subcommittees", []) or []
            }
    findings = []
    for committee in addendum if isinstance(addendum, list) else []:
        parent = committee.get("thomas_id")
        for sub in committee.get("subcommittees", []) or []:
            key = f"{parent}{sub.get('thomas_id')}"
            if sub.get("thomas_id") in known.get(parent, set()):
                findings.append(
                    {"key": key, "status": "redundant", "why": "the scraped catalog now lists it"}
                )
            else:
                findings.append(
                    {"key": key, "status": "missing_upstream", "why": "still absent upstream"}
                )
    return findings


def survey(repo: Path) -> dict[str, list[dict[str, str]]]:
    primary = load_yaml(repo / MEMBERSHIP_PRIMARY)
    addendum = load_yaml(repo / MEMBERSHIP_ADDENDUM)
    membership = []
    for key, entry in addendum.items():
        status, why = classify(entry, primary.get(key))
        membership.append({"key": key, "status": status, "why": why})
    return {
        "membership_addendum": membership,
        "committees_addendum": committee_addendum_status(repo),
    }


def _owned_ranges(lines: list[str], starts: list[int], limit: int) -> list[tuple[int, int]]:
    """Give each item its directly attached comments, its key, and its body.

    A comment block separated from the next item by a blank line is a section
    note, not part of the previous item, so a range ends at its last content line.
    """
    def is_content(line: str) -> bool:
        return bool(line.strip()) and not line.lstrip().startswith("#")

    ranges = []
    for n, start in enumerate(starts):
        first = start
        while first > 0 and lines[first - 1].lstrip().startswith("#"):
            first -= 1
        stop = starts[n + 1] if n + 1 < len(starts) else limit
        end = max(i for i in range(start, stop) if is_content(lines[i])) + 1
        ranges.append((first, end))
    return ranges


def remove_membership_keys(text: str, keys: set[str]) -> str:
    """Delete top-level keys and their own comment blocks, keeping all other bytes."""
    lines = text.splitlines(keepends=True)
    pattern = re.compile(r"^([A-Za-z0-9]+):\s*$")
    starts = [i for i, line in enumerate(lines) if pattern.match(line)]
    drop: set[int] = set()
    for start, (first, end) in zip(starts, _owned_ranges(lines, starts, len(lines))):
        if pattern.match(lines[start]).group(1) in keys:
            drop.update(range(first, end))
    return "".join(line for i, line in enumerate(lines) if i not in drop)


def remove_committee_subcommittees(text: str, keys: set[str]) -> str:
    """Delete addendum subcommittees by parent+child key.

    A parent entry left with no subcommittees and nothing else to add (only
    ``type`` and ``thomas_id``) is removed with its comments too.
    """
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if line.startswith("- ")]
    drop: set[int] = set()
    for first, end in _owned_ranges(lines, starts, len(lines)):
        parent = yaml.safe_load("".join(lines[first:end]))[0]
        subs = parent.get("subcommittees") or []
        doomed = {
            s.get("thomas_id") for s in subs if f"{parent['thomas_id']}{s.get('thomas_id')}" in keys
        }
        if not doomed:
            continue
        if len(doomed) == len(subs) and set(parent) <= {"type", "thomas_id", "subcommittees"}:
            drop.update(range(first, end))
            continue
        header = next(i for i in range(first, end) if lines[i].startswith("  subcommittees:"))
        stop = next(
            (i for i in range(header + 1, end)
             if lines[i].strip() and not lines[i].startswith(("  - ", "    ")) and not lines[i].lstrip().startswith("#")),
            end,
        )
        sub_starts = [i for i in range(header + 1, stop) if lines[i].startswith("  - ")]
        for sub_start, (sub_first, sub_end) in zip(sub_starts, _owned_ranges(lines, sub_starts, stop)):
            item = yaml.safe_load("".join(line[2:] for line in lines[sub_start:sub_end]))
            if item[0].get("thomas_id") in doomed:
                drop.update(range(sub_first, sub_end))
    return "".join(line for i, line in enumerate(lines) if i not in drop)


def apply_removals(repo: Path, redundant: list[dict[str, str]], findings: dict[str, list[dict[str, str]]]) -> None:
    membership_keys = {item["key"] for item in redundant if item in findings["membership_addendum"]}
    committee_keys = {item["key"] for item in redundant if item in findings["committees_addendum"]}
    if membership_keys:
        path = repo / MEMBERSHIP_ADDENDUM
        before = load_yaml(path)
        path.write_text(remove_membership_keys(path.read_text(), membership_keys))
        after = load_yaml(path)
        expected = {k: v for k, v in before.items() if k not in membership_keys}
        if after != expected:
            raise SyncError("removing membership addendum keys changed other data")
    if committee_keys:
        path = repo / COMMITTEES_ADDENDUM
        before = load_yaml(path)
        path.write_text(remove_committee_subcommittees(path.read_text(), committee_keys))
        expected = []
        for committee in before:
            subs = committee.get("subcommittees") or []
            kept = [s for s in subs if f"{committee['thomas_id']}{s.get('thomas_id')}" not in committee_keys]
            if subs and not kept and set(committee) <= {"type", "thomas_id", "subcommittees"}:
                continue
            if len(kept) != len(subs):
                committee = {**committee, "subcommittees": kept or None}
            expected.append(committee)
        if load_yaml(path) != expected:
            raise SyncError("removing committee addendum subcommittees changed other data")


def membership_changes(repo: Path, base: str) -> list[str]:
    """Committee codes whose scraped roster differs between ``base`` and the worktree."""
    try:
        before = yaml.safe_load(git(repo, "show", f"{base}:{MEMBERSHIP_PRIMARY}")) or {}
    except yaml.YAMLError as exc:
        raise SyncError(f"could not parse {MEMBERSHIP_PRIMARY} at {base}") from exc
    after = load_yaml(repo / MEMBERSHIP_PRIMARY)
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def fit(items: list[str], limit: int) -> tuple[list[str], int]:
    """The leading whole items that fit in ``limit`` characters, and how many are left out."""
    used = 0
    for n, item in enumerate(items):
        used += len(item) + 3  # "- " and a newline, or a separator.
        if used > limit:
            return items[:n], len(items) - n
    return items, 0


def bullet(items: list[str], empty: str, limit: int = LIST_LIMIT) -> str:
    shown, hidden = fit(items, limit)
    lines = [f"- {item}" for item in shown]
    if hidden:
        lines.append(f"- **{hidden} more not shown**, to fit GitHub's size limit; {FULL_REPORT}.")
    return "\n".join(lines) or empty


def inline(items: list[str]) -> str:
    shown, hidden = fit(items, LIST_LIMIT)
    return ", ".join(shown + ([f"and {hidden} more not shown ({FULL_REPORT})"] if hidden else [])) or "none"


def render_body(report: dict[str, Any]) -> str:
    upstream = report["upstream_commits"]
    kept = [
        f"`{item['key']}` ({item['status']}: {item['why']})"
        for item in report["addendum_status"]["membership_addendum"]
        + report["addendum_status"]["committees_addendum"]
        if item["status"] in KEEP
    ]
    removed = [f"`{item['key']}`: {item['why']}" for item in report["redundant_keys"]]
    roster = report["scraper_committees"]
    body = f"""## Summary
Daily sync of the LegAide fork with `unitedstates/congress-legislators` `main` (upstream head `{report['upstream_head'][:7]}`). Prepared by the LegAide roster sync. This repository supplies the congressional roster.

## Upstream changes
{bullet(upstream, "- None. Upstream had no new commits.")}

Files the upstream merge changed: {inline([f"`{f}`" for f in report["merge_files"]])}.

## Committee scraper
Ran `committee_membership.py` from `scripts` with {", ".join(SCRAPER_DEPS)}. It exited successfully.

Files the scraper changed: {inline([f"`{f}`" for f in report["scraper_files"]])}.
{f"Committees whose scraped roster changed ({len(roster)}): " + inline([f"`{k}`" for k in roster]) + "." if roster else "No committee roster changed."}

## Addendum keys removed
Downstream applies the membership addendum as a full per-key override, so a key upstream has caught up on overrides correct data.
{bullet(removed, "- None. Every addendum key still patches a gap.")}

Addendum keys kept: {inline(kept)}.

{dropped_edits_section(report)}{missing_bioguide_section(report["members_without_bioguide"])}## Merge decision
"""
    return body + merge_decision(report["merge_blockers"], BODY_LIMIT - len(body)) + "\n"


def dropped_edits_section(report: dict[str, Any]) -> str:
    dropped = report["dropped_edits"]
    if not dropped:
        return ""
    shown, hidden = fit(dropped, LIST_LIMIT)
    extent = "These are all the edits this fork had made to it"
    rest = ""
    if hidden:
        extent = f"This fork had made edits to it, and the first {len(shown)} of {len(dropped)} diff lines are below"
        rest = f"""
**{hidden} more lines not shown**, to fit GitHub's size limit. An edit this large usually means the fork carries a change upstream has not merged, such as a new Congress, and this pull request would undo it. See all of it with:
```sh
git diff {report["upstream_head"]}...{report["base"]} -- {LEGISLATORS}
```
"""
    return f"""## Local edits dropped
`{LEGISLATORS}` conflicted, so this pull request takes upstream's whole file. {extent} (`+` is a line we had added, `-` a line we had removed). Before merging, check whether upstream now has each fact, and put back any it lacks.
```diff
{chr(10).join(shown)}
```
{rest}
"""


def missing_bioguide_section(members: list[str]) -> str:
    if not members:
        return ""
    return f"""## Members without a Bioguide ID ({len(members)})
The app skips these current members until upstream publishes their IDs.
{bullet(members, "")}

"""


def merge_decision(blockers: list[str], limit: int = BODY_LIMIT) -> str:
    if not blockers:
        return ("Upstream-only: every changed file came from the upstream merge, the committee scraper or an "
                "addendum removal, and the sync tests passed. The workflow merges this pull request at its "
                "verified head commit.")
    intro = f"Not merged automatically. Reasons to wait ({len(blockers)}):\n"
    outro = "\n\nA person should review these files and decide whether the data should go live."
    # 200 characters for the line that says how many are not shown.
    return intro + bullet(blockers, "", limit - len(intro) - len(outro) - 200) + outro


def merge_blockers(final_files: list[str], merge_files: list[str], scraper_files: list[str]) -> list[str]:
    """Reasons the sync is not upstream-only, so a person must review it before it goes live.

    An upstream-only sync changes only what the upstream merge, the committee
    scraper, and addendum removals produced, and never this repository's
    workflow or LegAide sync code.
    """
    allowed = set(merge_files) | set(scraper_files) | {MEMBERSHIP_ADDENDUM, COMMITTEES_ADDENDUM}
    blockers = [f"`{f}` changed outside the upstream merge, the scraper and the addendum"
                for f in final_files if f not in allowed]
    blockers += [f"`{f}` is workflow or LegAide sync code" for f in final_files if f.startswith(".github/")]
    return blockers


def membership_blockers(repo: Path) -> list[str]:
    """The Clerk can still list departing members after upstream closes their terms.

    One line per committee: a new Congress leaves hundreds of such seats, and GitHub refuses a pull request
    description over 65,536 characters.
    """
    current = {row["id"].get("bioguide") for row in load_yaml(repo / LEGISLATORS)} - {None, ""}
    blockers = []
    for filename in (MEMBERSHIP_PRIMARY, MEMBERSHIP_ADDENDUM):
        for committee, members in load_yaml(repo / filename).items():
            blank = sum(not seat.get("bioguide") for seat in members)
            if blank:
                blockers.append(f"{filename}: {committee} has {blank} seat(s) without a Bioguide ID")
            departed = [seat["bioguide"] for seat in members if seat.get("bioguide") and seat["bioguide"] not in current]
            if departed:
                blockers.append(f"{filename}: {committee} lists {', '.join(departed)} outside {LEGISLATORS}")
    return blockers


def some(names: list[str], limit: int = 20) -> str:
    more = f" and {len(names) - limit} more" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def sitting_congress() -> int:
    """The Congress of today's date in Washington. A new one counts from the start of January 3, not from noon, so the
    morning sync that day already waits."""
    today = datetime.now(ZoneInfo("America/New_York")).date()
    return congress_on(today)


def congress_on(day: date) -> int:
    year = day.year if (day.month, day.day) >= (1, 3) else day.year - 1
    return (year - 1789) // 2 + 1


def by_committee(data: Any) -> dict[str, Any]:
    """A committee file's content per committee: membership files are keyed by it, committee lists carry it."""
    if isinstance(data, dict):
        return data
    found: dict[str, Any] = {}
    for row in data or []:
        found.setdefault(str(row.get("thomas_id")), []).append(row)
    return found


def marker_blockers(repo: Path, base: str) -> list[str]:
    """Committee changes in a chamber whose marker still names an earlier Congress.

    The app files every seat under the marked Congress, so a new Congress's assignments under an old marker would
    overwrite the titles shown for the old one's hearings. Joint committees follow the earlier marker, as in the app.
    A marker that is missing or unreadable counts as behind.
    """
    try:
        marked = yaml.safe_load(git(repo, "show", f"{base}:{MARKER}", check=False))
    except yaml.YAMLError:
        marked = None
    marked = marked if isinstance(marked, dict) else {}
    house, senate = (marked.get(chamber) if type(marked.get(chamber)) is int else 0 for chamber in ("house", "senate"))
    sitting = sitting_congress()
    blockers = []
    for filename in (MEMBERSHIP_PRIMARY, MEMBERSHIP_ADDENDUM, COMMITTEES_PRIMARY, COMMITTEES_ADDENDUM):
        before = by_committee(yaml.safe_load(git(repo, "show", f"{base}:{filename}")))
        after = by_committee(load_yaml(repo / filename))
        # An empty list and a missing key both mean nobody is listed.
        changed = sorted(k for k in set(before) | set(after) if (before.get(k) or []) != (after.get(k) or []))
        for chamber, congress in (("House", house), ("Senate", senate), ("joint", min(house, senate))):
            keys = [k for k in changed if {"H": "House", "S": "Senate"}.get(k[:1], "joint") == chamber]
            if keys and congress < sitting:
                blockers.append(f"`{filename}` changes {len(keys)} {chamber} committees, but `{MARKER}` marks "
                                f"Congress {congress or 'unknown'} and {sitting} is sitting: {some(keys)}")
    return blockers


def emptied_blockers(repo: Path, base: str) -> list[str]:
    """Committees with members on ``base`` and none now. Between Congresses the Clerk lists the new members before
    their assignments, and this repository's files must keep the old ones until a person moves the chamber's marker."""
    before = yaml.safe_load(git(repo, "show", f"{base}:{MEMBERSHIP_PRIMARY}")) or {}
    after = load_yaml(repo / MEMBERSHIP_PRIMARY)
    emptied = sorted(key for key, seats in before.items() if seats and not after.get(key))
    if not emptied:
        return []
    return [f"`{MEMBERSHIP_PRIMARY}` leaves {len(emptied)} committees without members: {', '.join(emptied)}"]


def incomplete_terms(legislators: list[dict[str, Any]]) -> dict[tuple, str]:
    """Terms that lack a required field, keyed so that the same term can be found in another revision."""
    found = {}
    for row in legislators:
        person = row["id"].get("govtrack") or row["id"].get("bioguide")
        for term in row.get("terms") or []:
            kind = term.get("type")
            required = TERM_FIELDS + {"sen": ("class",), "rep": ("district",)}.get(kind, ())
            lacking = [field for field in required if term.get(field) in (None, "")]  # District 0 is at large.
            if lacking:
                name = row.get("name", {})
                label = name.get("official_full") or f"{name.get('first', '')} {name.get('last', '')}".strip()
                found[person, kind, term.get("start"), *lacking] = f"{label or person} ({', '.join(lacking)})"
    return found


def incomplete_term_blockers(repo: Path, base: str) -> list[str]:
    """Terms this sync would leave incomplete. One already on ``base`` was accepted there and does not wait again."""
    before = incomplete_terms(yaml.safe_load(git(repo, "show", f"{base}:{LEGISLATORS}")) or [])
    after = incomplete_terms(load_yaml(repo / LEGISLATORS) or [])
    added = [label for key, label in after.items() if key not in before]
    if not added:
        return []
    return [f"`{LEGISLATORS}` adds {len(added)} terms that lack a required field: {some(added)}"]


def members_without_bioguide(legislators: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Current members upstream lists before their Bioguide ID exists. The app skips them with only a log line."""
    return [row for row in legislators if not row["id"].get("bioguide")]


def member_label(row: dict[str, Any]) -> str:
    name, term = row["name"], row["terms"][-1]
    full = name.get("official_full") or f"{name['first']} {name['last']}"
    return f"{'Sen.' if term['type'] == 'sen' else 'Rep.'} {full} ({term['state']})"


def missing_bioguide_blockers(repo: Path, base: str, missing: list[dict[str, Any]]) -> list[str]:
    """Members without an ID who are not already on ``base`` that way. A person accepts each of them once, so later
    unrelated updates still merge by themselves. Two members can share a name, so GovTrack IDs are compared, and a
    member without one always waits."""
    if not missing:
        return []
    before = members_without_bioguide(yaml.safe_load(git(repo, "show", f"{base}:{LEGISLATORS}")))
    accepted = {row["id"]["govtrack"] for row in before if row["id"].get("govtrack")}
    added = [member_label(row) for row in missing if row["id"].get("govtrack") not in accepted]
    if not added:
        return []
    return [f"`{LEGISLATORS}` adds {len(added)} without a Bioguide ID, whom the app would skip: {', '.join(added)}"]


def run(repo: Path) -> dict[str, Any]:
    base = git(repo, "rev-parse", "HEAD").strip()
    merged, resolved = merge_upstream(repo)
    merge_head = git(repo, "rev-parse", "HEAD").strip()
    merge_files = [f for f in git(repo, "diff", "--name-only", base, merge_head).splitlines() if f]
    dropped_edits = local_edits(repo, base, LEGISLATORS) if LEGISLATORS in resolved else []
    scrape(repo)
    scraper_files = [f for f in git(repo, "diff", "--name-only").splitlines() if f]
    # On a conflict day merge_head holds upstream's emptied file, so compare with the fork's own main instead.
    scraper_committees = membership_changes(repo, base if resolved else merge_head)
    findings = survey(repo)
    redundant = [
        item
        for item in findings["membership_addendum"] + findings["committees_addendum"]
        if item["status"] not in KEEP
    ]
    apply_removals(repo, redundant, findings)
    if git(repo, "diff", "--check", check=False).strip():
        raise SyncError("git diff --check found whitespace errors in the sync")
    if git(repo, "ls-files", "--others", "--exclude-standard").strip():
        raise SyncError("the sync left untracked files")
    final_files = [f for f in git(repo, "diff", "--name-only", base).splitlines() if f]
    missing = members_without_bioguide(load_yaml(repo / LEGISLATORS))
    return {
        # The scraper starts from upstream's side and silently skips a committee whose page fails to load, so a
        # resolved conflict waits for a person instead of reaching production, which reads main live.
        "merge_blockers": merge_blockers(final_files, merge_files, scraper_files)
        + [f"`{f}` took upstream's side of a merge conflict before the scrape" for f in resolved]
        + missing_bioguide_blockers(repo, base, missing)
        + marker_blockers(repo, base)
        + emptied_blockers(repo, base)
        + incomplete_term_blockers(repo, base)
        + membership_blockers(repo),
        "dropped_edits": dropped_edits,
        "members_without_bioguide": [member_label(row) for row in missing],
        # A quiet day is the common case: upstream added nothing, the scrape
        # moved nothing, and every addendum key still earns its place.
        "changed": bool(merged or final_files or redundant),
        "base": base,
        "upstream_head": git(repo, "rev-parse", "upstream/main").strip(),
        "upstream_commits": merged,
        "merge_files": merge_files,
        "scraper_files": scraper_files,
        "scraper_committees": scraper_committees,
        "redundant_keys": redundant,
        "changed_files": final_files,
        "addendum_status": findings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--body-file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = run(args.repo.resolve())
    except SyncError as exc:
        print(f"congress-legislators sync failed: {exc}", file=sys.stderr)
        return 1
    if report["changed"]:
        args.body_file.write_text(render_body(report))
    print(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
