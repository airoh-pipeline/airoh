"""Unit tests for airoh.handbook — a well-formed handbook passes, each break fails."""

import pytest

from airoh.handbook import (
    check_decisions,
    check_home,
    check_runs,
    last_update,
    run_commits,
)
from airoh.verify import FAIL, PASS, WARN, Project

FILLER = "This sentence has well over ten words so that no section is a stub here."

RECORD = """# {number}. Use a handbook

| Status | Date |
|---|---|
| Accepted | 2026-12-0{day} |

## Context

{filler}

## Decision

{filler}

## Consequences

{filler}

## Alternatives considered

{filler}

## Pages affected

- [Home](../index.md)
"""

RUN = """# 2026-12-10. A first run

| Status | Dates | Machine | Code |
|---|---|---|---|
| Done | 2026-12-10 to 2026-12-11 | elm | `demo` at `abc1234` |

## Goal

{filler}

## What was run

{filler}

## Outcome

Tables in demo.

## Problems met

None.

## What is left

Nothing.
"""


@pytest.fixture
def handbook(tmp_path):
    (tmp_path / "index.md").write_text("# Study\n\n- **Last update:** 2026-12-10.\n")
    decisions = tmp_path / "decisions"
    decisions.mkdir()
    rows = []
    for number, day in (("0001", 1), ("0002", 2)):
        (decisions / f"{number}-slug.md").write_text(
            RECORD.format(number=number, day=day, filler=FILLER))
        rows.append(f"| [{number}]({number}-slug.md) | x | Accepted | 2026-12-0{day} |")
    (decisions / "index.md").write_text("# Decisions\n\n" + "\n".join(rows) + "\n")
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "2026-12-10-first.md").write_text(RUN.format(filler=FILLER))
    (runs / "index.md").write_text("| [run](2026-12-10-first.md) |\n")
    return tmp_path


def project(root):
    return Project({}, root)


def test_well_formed_handbook_passes(handbook):
    for check in (check_home, check_decisions, check_runs):
        assert check(project(handbook)).status == PASS, check.__name__


def test_gap_in_numbering_fails(handbook):
    (handbook / "decisions/0002-slug.md").rename(handbook / "decisions/0003-slug.md")
    finding = check_decisions(project(handbook))
    assert finding.status == FAIL
    assert any("numbers are not" in detail for detail in finding.details)


def test_missing_section_fails(handbook):
    path = handbook / "decisions/0001-slug.md"
    path.write_text(path.read_text().replace("## Consequences", "## Notes"))
    finding = check_decisions(project(handbook))
    assert any("`## Consequences` is missing" in detail for detail in finding.details)


def test_unindexed_record_fails(handbook):
    (handbook / "decisions/0003-new.md").write_text(
        RECORD.format(number="0003", day=3, filler=FILLER))
    finding = check_decisions(project(handbook))
    assert any("no row for 0003-new.md" in detail for detail in finding.details)


def test_long_record_warns(handbook):
    path = handbook / "decisions/0001-slug.md"
    path.write_text(path.read_text() + ("word " * 1200))
    assert check_decisions(project(handbook)).status == WARN


def test_stale_home_fails(handbook):
    (handbook / "index.md").write_text("- **Last update:** 2026-12-01.\n")
    assert check_home(project(handbook)).status == FAIL


def test_run_with_unknown_status_fails(handbook):
    path = handbook / "runs/2026-12-10-first.md"
    path.write_text(path.read_text().replace("| Done |", "| Maybe |"))
    finding = check_runs(project(handbook))
    assert finding.status == FAIL and "Maybe" in finding.details[0]


def test_helpers(handbook):
    assert last_update(handbook) == "2026-12-10"
    assert run_commits(handbook) == {"2026-12-10-first.md": ["abc1234"]}
