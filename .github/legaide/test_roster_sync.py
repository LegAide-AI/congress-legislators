"""Tests for roster_sync.py. Run: uv run --no-project --with pytest --with pyyaml pytest .github/legaide"""
from __future__ import annotations

import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))
import roster_sync as module  # noqa: E402

MARKED_119 = "house: 119\nsenate: 119\n"


@pytest.fixture(autouse=True)
def the_119th_congress_sits(monkeypatch) -> None:
    """The daily job runs these tests first, so none may depend on the day."""
    monkeypatch.setattr(module, "sitting_congress", lambda: 119)


def member(bioguide: str, rank: int, title: str | None = None) -> dict:
    entry = {"name": bioguide, "bioguide": bioguide, "party": "majority", "rank": rank}
    if title:
        entry["title"] = title
    return entry


# The SSBU shape observed on 2026-09-02: senate.gov published the chair the
# addendum existed to supply, and upstream ranks the chair 1 while the frozen
# addendum kept the older ordering, so the key had begun overriding correct data.
SSBU_ADDENDUM = [member("G000386", 1), member("C000880", 2), member("J000293", 3, "Chairman")]
SSBU_PRIMARY = [member("J000293", 1, "Chairman"), member("G000386", 2), member("C000880", 3)]


def test_redundant_when_upstream_supplies_the_title_and_reorders() -> None:
    status, why = module.classify(SSBU_ADDENDUM, SSBU_PRIMARY)
    assert status == "redundant"
    assert "overriding correct data" in why


def test_redundant_when_upstream_is_identical() -> None:
    assert module.classify(SSBU_PRIMARY, list(SSBU_PRIMARY))[0] == "redundant"


@pytest.mark.parametrize(
    ("addendum", "primary", "status"),
    [
        ([member("L000491", 1, "Chairman")], None, "missing_upstream"),
        ([member("M001217", 1, "Ranking Member"), member("S000344", 2)],
         [member("S000344", 1, "Ranking Member")], "roster_differs"),
        ([member("W000437", 1, "Chairman")], [member("W000437", 1, "Cochairman")], "titles_differ"),
    ],
)
def test_gap_patching_keys_are_kept(addendum, primary, status) -> None:
    assert module.classify(addendum, primary)[0] == status
    assert status in module.KEEP


MEMBERSHIP = """\
# About JCSE, which stays.
JCSE:
- name: A
  rank: 1
  bioguide: A000001
# About SSBU, which goes.
# A second comment line about SSBU.
SSBU:
- name: B
  rank: 1
  bioguide: B000001

# Section note about the HSFA keys below, after a blank line. It stays.

# About HSFA13, which stays.
HSFA13:
- name: C
  rank: 1
  bioguide: C000001
"""


def test_removing_a_membership_key_takes_only_its_own_block() -> None:
    result = module.remove_membership_keys(MEMBERSHIP, {"SSBU"})
    assert "SSBU" not in result
    assert "# About JCSE, which stays.\nJCSE:" in result
    assert "# About HSFA13, which stays.\nHSFA13:" in result
    assert "# Section note about the HSFA keys below" in result
    assert set(yaml.safe_load(result)) == {"JCSE", "HSFA13"}


COMMITTEES = """\
# File header about HXHR, separated by a blank line. It stays.

# HSBA gap.
- type: house
  thomas_id: HSBA
  subcommittees:
  - name: Task Force
    thomas_id: '98'
# HSFA gaps.
- type: house
  thomas_id: HSFA
  subcommittees:
  - name: Old
    thomas_id: '13'
  # Still missing upstream.
  - name: New
    thomas_id: '17'
- type: house
  name: Commission
  thomas_id: HXHR
"""


def test_removing_the_only_subcommittee_drops_a_bare_parent() -> None:
    result = module.remove_committee_subcommittees(COMMITTEES, {"HSBA98"})
    assert "HSBA" not in result and "# HSBA gap." not in result
    assert result.startswith("# File header about HXHR")
    assert [c["thomas_id"] for c in yaml.safe_load(result)] == ["HSFA", "HXHR"]


def test_removing_one_subcommittee_keeps_its_siblings() -> None:
    result = module.remove_committee_subcommittees(COMMITTEES, {"HSFA13"})
    parsed = yaml.safe_load(result)
    assert parsed[1]["subcommittees"] == [{"name": "New", "thomas_id": "17"}]
    assert "# Still missing upstream." in result and "# HSFA gaps." in result
    assert len(parsed) == 3


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, text=True,
                          capture_output=True).stdout


def test_end_to_end_merges_upstream_and_drops_a_redundant_key(tmp_path, monkeypatch) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    git(upstream, "config", "user.email", "t@example.com")
    git(upstream, "config", "user.name", "t")
    jcse_upstream = [member("W000437", 1, "Cochairman")]
    (upstream / module.MEMBERSHIP_PRIMARY).write_text(
        yaml.safe_dump({"SSBU": SSBU_ADDENDUM, "JCSE": jcse_upstream}))
    (upstream / module.COMMITTEES_PRIMARY).write_text("[]\n")
    (upstream / "legislators-current.yaml").write_text(yaml.safe_dump([
        {"id": {"bioguide": key}} for key in ["W000437", "J000293", "C000880", "G000386"]
    ]))
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "base")
    fork = tmp_path / "fork"
    git(tmp_path, "clone", "-q", str(upstream), str(fork))
    git(fork, "config", "user.email", "t@example.com")
    git(fork, "config", "user.name", "t")
    (fork / module.MEMBERSHIP_ADDENDUM).write_text(
        "# About SSBU.\n" + yaml.safe_dump({"SSBU": SSBU_ADDENDUM})
        + "# About JCSE, which stays.\n" + yaml.safe_dump({"JCSE": [member("W000437", 1, "Chairman")]}))
    (fork / module.COMMITTEES_ADDENDUM).write_text("[]\n")
    (fork / module.MARKER).write_text(MARKED_119)
    git(fork, "add", ".")
    git(fork, "commit", "-qm", "addendum")
    (upstream / module.MEMBERSHIP_PRIMARY).write_text(
        yaml.safe_dump({"SSBU": SSBU_PRIMARY, "JCSE": jcse_upstream}))
    git(upstream, "commit", "-qam", "Senate publishes the SSBU chair")
    git(fork, "remote", "add", "upstream", str(upstream))
    git(fork, "fetch", "-q", "upstream")
    monkeypatch.setattr(module, "scrape", lambda repo: None)

    report = module.run(fork)

    assert report["changed"] is True
    assert [c.split(" ", 1)[1] for c in report["upstream_commits"]] == ["Senate publishes the SSBU chair"]
    assert [k["key"] for k in report["redundant_keys"]] == ["SSBU"]
    assert (fork / module.MEMBERSHIP_ADDENDUM).read_text().startswith("# About JCSE, which stays.\nJCSE:")
    body = module.render_body(report)
    assert "`SSBU`: the scraped data supplies every title" in body
    assert "Senate publishes the SSBU chair" in body
    assert report["merge_blockers"] == []
    assert "The workflow merges this pull request" in body


def test_a_change_outside_the_upstream_merge_blocks_the_merge() -> None:
    # An upstream merge that touches workflow code, or any file the merge, scraper and addendum
    # removals did not produce, is not upstream-only and needs a person.
    assert module.merge_blockers(
        [module.MEMBERSHIP_PRIMARY, module.MEMBERSHIP_ADDENDUM], [module.MEMBERSHIP_PRIMARY], []) == []
    blockers = module.merge_blockers(
        [".github/workflows/x.yml", "legislators-current.yaml"], [".github/workflows/x.yml"], [])
    assert blockers == ["`legislators-current.yaml` changed outside the upstream merge, the scraper and the addendum",
                        "`.github/workflows/x.yml` is workflow or LegAide sync code"]
    assert "Not merged automatically" in module.merge_decision(blockers)


def test_quiet_day_proposes_nothing(tmp_path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump({"JCSE": [member("W000437", 1, "Cochairman")]}))
    (repo / module.MEMBERSHIP_ADDENDUM).write_text(yaml.safe_dump({"JCSE": [member("W000437", 1, "Chairman")]}))
    (repo / module.COMMITTEES_PRIMARY).write_text("[]\n")
    (repo / module.COMMITTEES_ADDENDUM).write_text("[]\n")
    (repo / module.MARKER).write_text(MARKED_119)
    (repo / "legislators-current.yaml").write_text(yaml.safe_dump([
        {"id": {"bioguide": key}} for key in ["W000437"]
    ]))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    git(repo, "remote", "add", "upstream", str(repo))
    git(repo, "fetch", "-q", "upstream")
    monkeypatch.setattr(module, "scrape", lambda repo: None)

    assert module.run(repo)["changed"] is False

    # A following scrape can put a resigned member back even with no upstream changes.
    def stale_scrape(path: Path) -> None:
        (path / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump(
            {"JCSE": [member("W000437", 1, "Cochairman")], "HSII": [member("B000825", 1)]}))

    monkeypatch.setattr(module, "scrape", stale_scrape)
    report = module.run(repo)
    assert report["changed"]
    assert report["merge_blockers"] == [
        f"{module.MEMBERSHIP_PRIMARY}: HSII lists B000825 outside legislators-current.yaml"
    ]


def test_upstream_conflict_aborts_and_fails_closed(tmp_path) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    (upstream / "legislators-historical.yaml").write_text("a: 1\n")
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "base")
    fork = tmp_path / "fork"
    git(tmp_path, "clone", "-q", str(upstream), str(fork))
    (fork / "legislators-historical.yaml").write_text("a: 2\n")
    git(fork, "commit", "-qam", "fork edit")
    (upstream / "legislators-historical.yaml").write_text("a: 3\n")
    git(upstream, "commit", "-qam", "upstream edit")
    git(fork, "remote", "add", "upstream", str(upstream))
    git(fork, "fetch", "-q", "upstream")
    head = git(fork, "rev-parse", "HEAD")
    body = tmp_path / "body.md"

    assert module.main(["--repo", str(fork), "--body-file", str(body)]) == 1
    assert not body.exists()
    assert git(fork, "rev-parse", "HEAD") == head
    assert git(fork, "status", "--porcelain") == ""


def test_a_new_congress_clearing_the_scraped_committee_files_merges_with_upstreams_side(tmp_path) -> None:
    """Upstream empties committee-membership-current.yaml when a Congress begins (2025-01-03) while the fork holds its
    own scrape. That conflict takes upstream's side so the scraper can run."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    (upstream / module.MEMBERSHIP_PRIMARY).write_text("HSAG:\n- bioguide: A000001\n")
    (upstream / "legislators-current.yaml").write_text("a: 1\n")
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "base")
    fork = tmp_path / "fork"
    git(tmp_path, "clone", "-q", str(upstream), str(fork))
    git(fork, "config", "user.email", "t@example.com")
    git(fork, "config", "user.name", "t")
    (fork / module.MEMBERSHIP_PRIMARY).write_text("HSAG:\n- bioguide: B000002\n")
    git(fork, "commit", "-qam", "daily scrape")
    (upstream / module.MEMBERSHIP_PRIMARY).write_text("{}\n")
    (upstream / "legislators-current.yaml").write_text("a: 2\n")
    git(upstream, "commit", "-qam", "2026 election results")
    git(fork, "remote", "add", "upstream", str(upstream))
    git(fork, "fetch", "-q", "upstream")

    assert module.merge_upstream(fork) == (
        [git(upstream, "log", "--oneline", "-1").strip()],
        [module.MEMBERSHIP_PRIMARY],
    )
    assert (fork / module.MEMBERSHIP_PRIMARY).read_text() == "{}\n"
    assert (fork / "legislators-current.yaml").read_text() == "a: 2\n"
    assert git(fork, "status", "--porcelain") == ""
    assert git(fork, "rev-parse", "HEAD^2").strip() == git(upstream, "rev-parse", "HEAD").strip()


TERM = ("  terms:\n  - type: rep\n    state: OH\n    district: 1\n    party: Democrat\n"
        "    start: '{0}-01-03'\n    end: '{1}-01-03'\n")


def new_congress_repos(tmp_path: Path, other_conflict: str | None = None) -> Path:
    """A fork with a daily scrape and its own legislators edit, and an upstream that has moved to a new Congress."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    git(upstream, "config", "user.email", "t@example.com")
    git(upstream, "config", "user.name", "t")
    staying = "- id:\n    bioguide: A000001\n  name:\n    last: Able\n" + TERM.format(2025, 2027)
    leaving = "- id:\n    bioguide: B000002\n  name:\n    last: Baker Cole\n" + TERM.format(2025, 2027)
    arriving = "- id:\n    bioguide: C000003\n  name:\n    last: Dunn\n" + TERM.format(2027, 2029)
    (upstream / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump({"HSAG": [member("A000001", 1)]}))
    (upstream / module.MEMBERSHIP_ADDENDUM).write_text("{}\n")
    (upstream / module.COMMITTEES_PRIMARY).write_text("[]\n")
    (upstream / module.COMMITTEES_ADDENDUM).write_text("[]\n")
    (upstream / module.MARKER).write_text(MARKED_119)
    (upstream / "legislators-current.yaml").write_text(staying + leaving)
    (upstream / "legislators-historical.yaml").write_text("a: 1\n")
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "base")
    fork = tmp_path / "fork"
    git(tmp_path, "clone", "-q", str(upstream), str(fork))
    git(fork, "config", "user.email", "t@example.com")
    git(fork, "config", "user.name", "t")
    (fork / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump({"HSAG": [member("B000002", 1)]}))
    (fork / "legislators-current.yaml").write_text(
        staying + leaving.replace("  terms:", "  other_names:\n  - last: Cole\n  terms:"))
    if other_conflict:
        (fork / other_conflict).write_text("a: 2\n")
    git(fork, "commit", "-qam", "daily scrape and a local correction")
    (upstream / module.MEMBERSHIP_PRIMARY).write_text("{}\n")
    (upstream / "legislators-current.yaml").write_text(staying.replace("2027", "2029") + arriving)
    (upstream / "legislators-historical.yaml").write_text("a: 3\n")
    git(upstream, "commit", "-qam", "2026 election results")
    git(fork, "remote", "add", "upstream", str(upstream))
    git(fork, "fetch", "-q", "upstream")
    return fork


def test_a_new_congress_that_also_conflicts_with_a_local_legislators_edit_waits_and_lists_the_edit(
    tmp_path, monkeypatch
) -> None:
    """Upstream's 120th-Congress draft (unitedstates/congress-legislators#1082) conflicts in both files at once."""
    fork = new_congress_repos(tmp_path)
    monkeypatch.setattr(module, "scrape", lambda repo: None)

    report = module.run(fork)

    assert (fork / "legislators-current.yaml").read_text() == git(fork, "show", "upstream/main:legislators-current.yaml")
    assert report["merge_blockers"] == [
        f"`{name}` took upstream's side of a merge conflict before the scrape"
        for name in (module.MEMBERSHIP_PRIMARY, "legislators-current.yaml")
    ] + [EMPTIED]
    assert [line for line in report["dropped_edits"] if line[0] in "+-"] == ["+  other_names:", "+  - last: Cole"]
    body = module.render_body(report)
    assert "Not merged automatically" in body
    assert "bioguide: B000002\n+  other_names:\n+  - last: Cole\n" in body


def test_departed_members_seats_take_one_line_per_committee(tmp_path) -> None:
    """The Clerk still listed 682 such seats against upstream's 120th-Congress draft. One line each brought the pull
    request description within 1,000 characters of GitHub's limit."""
    (tmp_path / "legislators-current.yaml").write_text(yaml.safe_dump([{"id": {"bioguide": "A000001"}}]))
    seats = [member("B000002", 1), member("A000001", 2), member("D000004", 3)]
    (tmp_path / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump({"HSAG": seats}))
    (tmp_path / module.MEMBERSHIP_ADDENDUM).write_text("{}\n")

    assert module.membership_blockers(tmp_path) == [
        f"{module.MEMBERSHIP_PRIMARY}: HSAG lists B000002, D000004 outside legislators-current.yaml"
    ]


def test_members_without_a_bioguide_id_are_listed(tmp_path, monkeypatch) -> None:
    """Upstream's 120th-Congress draft gives 11 new senators a blank ID, and the app skips them."""
    fork = new_congress_repos(tmp_path)
    with (tmp_path / "upstream" / "legislators-current.yaml").open("a") as current:
        current.write("- id:\n    bioguide: ''\n  name:\n    first: Eve\n    last: Ford\n"
                      "  terms:\n  - type: sen\n    state: SC\n    class: 2\n    party: Democrat\n    start: '2027-01-03'\n    end: '2033-01-03'\n")
    git(tmp_path / "upstream", "commit", "-qam", "a senator without an ID yet")
    git(fork, "fetch", "-q", "upstream")
    monkeypatch.setattr(module, "scrape", lambda repo: None)

    report = module.run(fork)

    assert report["members_without_bioguide"] == ["Sen. Eve Ford (SC)"]
    assert "## Members without a Bioguide ID (1)" in module.render_body(report)
    assert "- Sen. Eve Ford (SC)\n" in module.render_body(report)


NO_ID = ("- id:\n    bioguide: ''\n    govtrack: {1}\n  name:\n    first: {0}\n    last: Ford\n"
         "  terms:\n  - type: sen\n    state: SC\n    class: 2\n    party: Democrat\n    start: '2027-01-03'\n    end: '2033-01-03'\n")


@pytest.fixture
def sync(tmp_path, monkeypatch):
    """Publish a new legislators file upstream, sync it into the fork and return the reasons to wait."""
    fork, upstream = new_congress_repos(tmp_path), tmp_path / "upstream"
    current = upstream / "legislators-current.yaml"
    git(fork, "reset", "-q", "--hard", "upstream/main")  # No conflict, so nothing else blocks.
    monkeypatch.setattr(module, "scrape", lambda repo: None)
    start = current.read_text()

    def run(added: str, **replaced: str) -> list[str]:
        text = start + added
        for old, new in replaced.items():
            text = text.replace(old, new)
        current.write_text(text)
        git(upstream, "commit", "-qam", "update")
        git(fork, "fetch", "-q", "upstream")
        report = module.run(fork)
        assert report["changed"]
        return report["merge_blockers"]

    return run


EMPTIED = f"`{module.MEMBERSHIP_PRIMARY}` leaves 1 committees without members: HSAG"


def waits_for(name: str) -> list[str]:
    return [f"`legislators-current.yaml` adds 1 without a Bioguide ID, whom the app would skip: Sen. {name} Ford (SC)"]


def test_only_an_update_that_adds_members_without_an_id_waits(sync) -> None:
    """The app would skip them, so a person accepts each once. Later updates to that roster merge by themselves."""
    eve, gil = NO_ID.format("Eve", 1), NO_ID.format("Gil", 2)
    assert sync(eve) == waits_for("Eve")
    assert sync(eve, Dunn="Dunne") == []
    assert sync(eve + gil) == waits_for("Gil")
    assert sync(eve.replace("''", "F000001") + gil) == []
    # An ID that upstream loses is as missing as one that never came.
    assert sync(eve + gil) == waits_for("Eve")


def test_a_member_without_an_id_is_told_apart_by_govtrack_id_and_not_by_name(sync) -> None:
    eve, namesake = NO_ID.format("Eve", 1), NO_ID.format("Eve", 2)
    assert sync(eve) == waits_for("Eve")
    assert sync(eve + namesake) == waits_for("Eve")
    assert sync(eve) == []
    assert sync(namesake) == waits_for("Eve")
    unknown = namesake.replace("    govtrack: 2\n", "")
    assert sync(unknown) == waits_for("Eve")
    assert sync(unknown, Dunn="Dunne") == waits_for("Eve")


def test_a_new_congress_that_conflicts_in_any_other_file_still_aborts(tmp_path) -> None:
    fork = new_congress_repos(tmp_path, other_conflict="legislators-historical.yaml")
    head = git(fork, "rev-parse", "HEAD")
    body = tmp_path / "body.md"

    assert module.main(["--repo", str(fork), "--body-file", str(body)]) == 1
    assert not body.exists()
    assert git(fork, "rev-parse", "HEAD") == head
    assert git(fork, "status", "--porcelain") == ""


def test_a_sync_that_took_upstreams_side_waits_for_a_person(tmp_path, monkeypatch) -> None:
    """The scraper rebuilds from upstream's emptied file and skips committees whose pages fail, so production, which
    reads main live, must not get that result without review."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    (upstream / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump({"HSAG": [member("A000001", 1)]}))
    (upstream / module.MEMBERSHIP_ADDENDUM).write_text("{}\n")
    (upstream / module.COMMITTEES_PRIMARY).write_text("[]\n")
    (upstream / module.COMMITTEES_ADDENDUM).write_text("[]\n")
    (upstream / module.MARKER).write_text(MARKED_119)
    (upstream / "legislators-current.yaml").write_text(yaml.safe_dump([
        {"id": {"bioguide": key}} for key in ["A000001", "B000002"]
    ]))
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "base")
    fork = tmp_path / "fork"
    git(tmp_path, "clone", "-q", str(upstream), str(fork))
    git(fork, "config", "user.email", "t@example.com")
    git(fork, "config", "user.name", "t")
    (fork / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump({"HSAG": [member("B000002", 1)]}))
    git(fork, "commit", "-qam", "daily scrape")
    (upstream / module.MEMBERSHIP_PRIMARY).write_text("{}\n")
    git(upstream, "commit", "-qam", "2026 election results")
    git(fork, "remote", "add", "upstream", str(upstream))
    git(fork, "fetch", "-q", "upstream")
    monkeypatch.setattr(module, "scrape", lambda repo: None)

    report = module.run(fork)

    assert report["merge_blockers"] == [f"`{module.MEMBERSHIP_PRIMARY}` took upstream's side of a merge conflict before the scrape", EMPTIED]
    assert "Not merged automatically" in module.merge_decision(report["merge_blockers"])


def test_a_sync_that_empties_a_committee_waits(tmp_path, monkeypatch) -> None:
    """The Clerk lists a new Congress's members before their assignments. With no departed member left in the addendum,
    nothing else would hold a sync that drops every House seat."""
    fork = new_congress_repos(tmp_path)
    git(fork, "reset", "-q", "--hard", "upstream/main")
    seats = {"HSAG": [member("A000001", 1)], "HSAP": [member("A000001", 1)], "HSAS": []}
    (fork / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump(seats))
    git(fork, "commit", "-qam", "assignments")

    def scrape_to(after: dict) -> list[str]:
        monkeypatch.setattr(module, "scrape", lambda repo: (repo / module.MEMBERSHIP_PRIMARY).write_text(
            yaml.safe_dump(after)))
        return module.run(fork)["merge_blockers"]

    assert scrape_to({"HSAG": [], "HSAS": []}) == [
        f"`{module.MEMBERSHIP_PRIMARY}` leaves 2 committees without members: HSAG, HSAP"]
    # A change of members, and a committee that was already empty, are ordinary.
    assert scrape_to(seats | {"HSAG": [member("C000003", 1)]}) == []


def test_a_committee_seat_without_an_id_waits(tmp_path) -> None:
    """A senator accepted without an ID can appear on a committee page, and the scraper writes the blank ID."""
    (tmp_path / "legislators-current.yaml").write_text(yaml.safe_dump([{"id": {"bioguide": ""}}]))
    (tmp_path / module.MEMBERSHIP_PRIMARY).write_text(yaml.safe_dump({"SSJU": [member("", 1), member("", 2)]}))
    (tmp_path / module.MEMBERSHIP_ADDENDUM).write_text("{}\n")

    assert module.membership_blockers(tmp_path) == [
        f"{module.MEMBERSHIP_PRIMARY}: SSJU has 2 seat(s) without a Bioguide ID"]


@pytest.mark.parametrize(("line", "blank", "field"), [
    ("    party: Democrat\n", "", "party"),
    ("    end: '2029-01-03'\n", "    end: ''\n", "end"),
    ("    district: 1\n", "", "district"),
])
def test_a_new_term_that_lacks_a_field_waits_once(sync, line, blank, field) -> None:
    complete = "- id:\n    bioguide: F000001\n    govtrack: 9\n  name:\n    first: Eve\n    last: Ford\n" + TERM.format(2027, 2029)
    incomplete = complete.replace(line, blank)
    assert incomplete != complete

    assert sync(incomplete) == [
        f"`legislators-current.yaml` adds 1 terms that lack a required field: Eve Ford ({field})"]
    assert sync(incomplete, Dunn="Dunne") == []  # Merged by a person, so accepted.
    assert sync(complete) == []
    assert sync(complete.replace("district: 1", "district: 0")) == []


def big_report(blockers: list[str]) -> dict:
    many = [f"{n:05} " + "x" * 60 for n in range(15_000)]
    return {
        "upstream_head": "a" * 40, "base": "b" * 40, "upstream_commits": many, "merge_files": many,
        "scraper_files": [], "scraper_committees": many, "dropped_edits": ["+" + line for line in many],
        "redundant_keys": [{"key": line, "why": "w"} for line in many], "members_without_bioguide": many,
        "addendum_status": {"membership_addendum": [{"key": line, "status": "roster_differs", "why": "w"} for line in many],
                            "committees_addendum": []},
        "merge_blockers": blockers,
    }


def test_an_oversized_description_fits_and_keeps_every_blocker() -> None:
    """On 2027-01-02 a replay of a conflict with the 120th-Congress draft wrote 394,455 characters. GitHub refuses over
    65,536, so the pull request would never have opened."""
    blockers = [f"{module.MEMBERSHIP_PRIMARY}: HS{n:03} lists B000002 outside legislators-current.yaml" for n in range(150)]
    body = module.render_body(big_report(blockers))

    assert len(body) <= module.BODY_LIMIT
    assert all(f"- {blocker}\n" in body for blocker in blockers)
    assert "Reasons to wait (150)" in body
    assert "more lines not shown**, to fit GitHub's size limit" in body
    assert f"git diff {'a' * 40}...{'b' * 40} -- legislators-current.yaml" in body
    assert body.count("```") == 4
    assert body.rstrip().endswith("whether the data should go live.")


def test_blockers_too_long_for_the_description_say_how_many_are_missing() -> None:
    body = module.render_body(big_report([f"blocker {n} " + "y" * 100 for n in range(2_000)]))
    shown = body.count("- blocker ")

    assert len(body) <= module.BODY_LIMIT
    assert shown > 50
    assert "Reasons to wait (2000)" in body and f"- **{2_000 - shown} more not shown**" in body


def test_an_ordinary_description_is_not_shortened() -> None:
    report = big_report([]) | {key: ["one"] for key in (
        "upstream_commits", "merge_files", "scraper_committees", "dropped_edits", "members_without_bioguide")}
    report |= {"redundant_keys": [], "addendum_status": {"membership_addendum": [], "committees_addendum": []}}
    body = module.render_body(report)

    assert "not shown" not in body and "git diff" not in body
    assert "These are all the edits this fork had made to it" in body
    assert "The workflow merges this pull request" in body


@pytest.mark.parametrize(("day", "congress"), [
    (date(2026, 12, 31), 119), (date(2027, 1, 2), 119), (date(2027, 1, 3), 120), (date(2028, 1, 2), 120),
    (date(2029, 1, 2), 120), (date(2029, 1, 3), 121),
])
def test_a_congress_starts_on_january_3_of_an_odd_year(day, congress) -> None:
    assert module.congress_on(day) == congress


SEATED = {"HSAG": [member("A000001", 1)], "SSJU": [member("A000001", 1)], "JSEC": [member("A000001", 1)], "SSCM39": []}


@pytest.fixture
def assignments(tmp_path, monkeypatch):
    """Scrape new assignments in the 120th Congress under the given marker and return the reasons to wait."""
    fork = new_congress_repos(tmp_path)
    git(fork, "reset", "-q", "--hard", "upstream/main")
    monkeypatch.setattr(module, "sitting_congress", lambda: 120)

    def run(marker: str | None, *changed: str, filename: str = module.MEMBERSHIP_PRIMARY) -> list[str]:
        git(fork, "reset", "-q", "--hard", "upstream/main")
        for name in (module.MEMBERSHIP_PRIMARY, module.MEMBERSHIP_ADDENDUM):
            # The addendum seats someone else, so the sync never finds it redundant.
            (fork / name).write_text(yaml.safe_dump(
                SEATED if name == module.MEMBERSHIP_PRIMARY else {"HSAG": [member("C000003", 1, "Chairman")]}))
        committees = [{"thomas_id": key, "name": key} for key in SEATED]
        (fork / module.COMMITTEES_PRIMARY).write_text(yaml.safe_dump(committees))
        (fork / module.MARKER).write_text(marker or "")
        if marker is None:
            git(fork, "rm", "-qf", "--cached", module.MARKER)
            (fork / module.MARKER).unlink()
        git(fork, "add", ".")
        git(fork, "commit", "-qm", "assignments")

        def scrape(repo: Path) -> None:
            path = repo / filename
            data = yaml.safe_load(path.read_text())
            if isinstance(data, dict):
                data |= {key: [member("C000003", 1)] for key in changed}
            else:
                data = [row | {"name": "New"} if row["thomas_id"] in changed else row for row in data]
            path.write_text(yaml.safe_dump(data, sort_keys=False))

        monkeypatch.setattr(module, "scrape", scrape)
        return module.run(fork)["merge_blockers"]

    return run


def behind(chamber: str, key: str, marked: int | str = 119, filename: str = module.MEMBERSHIP_PRIMARY) -> str:
    return (f"`{filename}` changes 1 {chamber} committees, but `{module.MARKER}` marks Congress {marked} "
            f"and 120 is sitting: {key}")


HOUSE_MOVED, SENATE_MOVED = "house: 120\nsenate: 119\n", "house: 119\nsenate: 120\n"
BOTH_MOVED = "house: 120\nsenate: 120\n"


@pytest.mark.parametrize(("marker", "changed", "expected"), [
    (MARKED_119, ("HSAG", "SSJU", "JSEC"), [behind("House", "HSAG"), behind("Senate", "SSJU"), behind("joint", "JSEC")]),
    # A chamber that has moved merges, while the other and the joint committees wait.
    (HOUSE_MOVED, ("HSAG",), []),
    (HOUSE_MOVED, ("HSAG", "SSJU", "JSEC"), [behind("Senate", "SSJU"), behind("joint", "JSEC")]),
    (SENATE_MOVED, ("SSJU",), []),
    (SENATE_MOVED, ("HSAG", "SSJU", "JSEC"), [behind("House", "HSAG"), behind("joint", "JSEC")]),
    (BOTH_MOVED, ("HSAG", "SSJU", "JSEC"), []),
    # A list that was empty counts too.
    (MARKED_119, ("SSCM39",), [behind("Senate", "SSCM39")]),
    # A marker nobody can read holds every change.
    (None, ("HSAG",), [behind("House", "HSAG", "unknown")]),
    ("house: '120'\nsenate: 120\n", ("HSAG",), [behind("House", "HSAG", "unknown")]),
    ("house: [120\n", ("HSAG",), [behind("House", "HSAG", "unknown")]),
])
def test_assignments_wait_until_their_chambers_marker_moves(assignments, marker, changed, expected) -> None:
    """A complete set of new lists leaves no committee empty, so nothing else would hold it under the old marker."""
    assert assignments(marker, *changed) == expected


@pytest.mark.parametrize(("filename", "key"), [
    (module.MEMBERSHIP_ADDENDUM, "JSEC"), (module.COMMITTEES_PRIMARY, "HSAG")])
def test_the_other_committee_files_wait_too(assignments, filename, key) -> None:
    chamber = "joint" if key[0] == "J" else "House"
    assert assignments(MARKED_119, key, filename=filename) == [behind(chamber, key, filename=filename)]
    assert assignments(BOTH_MOVED, key, filename=filename) == []


def test_unchanged_committees_do_not_hold_other_updates(sync, monkeypatch) -> None:
    monkeypatch.setattr(module, "sitting_congress", lambda: 120)
    assert sync("", Dunn="Dunne") == []
    assert sync("", Dunn="Donne") == []
