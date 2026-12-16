"""Unit tests for airoh.review — the feedback log, the rounds, and new_round."""

import subprocess

import pytest

from airoh.review import (
    FEEDBACK_COLUMNS,
    check_feedback,
    check_private_remote,
    check_rounds,
    new_round,
)
from airoh.verify import FAIL, PASS, SKIP, Project

GOOD_ROW = {"id": "R1-001", "round": "1", "channel": "email", "type": "praise",
            "decision": "no-action", "status": "done", "rationale": "praise"}


def write_log(root, rows):
    (root / "feedback").mkdir(exist_ok=True)
    lines = [",".join(FEEDBACK_COLUMNS)]
    for row in rows:
        lines.append(",".join(row.get(column, "") for column in FEEDBACK_COLUMNS))
    (root / "feedback/feedback_log.csv").write_text("\n".join(lines) + "\n")


@pytest.fixture
def review(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text(
        "# Review\n\n| Round | | Folder | Opened |\n|---|---|---|---|\n")
    write_log(tmp_path, [GOOD_ROW])
    return tmp_path


def project(root):
    return Project({}, root)


def test_good_log_passes(review):
    assert check_feedback(project(review)).status == PASS


@pytest.mark.parametrize("change, message", [
    ({"id": "R1-1"}, "not R<round>-<nnn>"),
    ({"round": "2"}, "but round"),
    ({"status": "finished"}, "status `finished`"),
    ({"rationale": ""}, "neither commit_or_pr nor rationale"),
])
def test_bad_row_fails(review, change, message):
    write_log(review, [{**GOOD_ROW, **change}])
    finding = check_feedback(project(review))
    assert finding.status == FAIL
    assert any(message in detail for detail in finding.details)


def test_duplicate_id_fails(review):
    write_log(review, [GOOD_ROW, GOOD_ROW])
    finding = check_feedback(project(review))
    assert any("duplicate id R1-001" in detail for detail in finding.details)


def test_new_round_numbers_and_lists(review):
    assert check_rounds(project(review)).status == SKIP
    first = new_round(review, "coauthor-check", today="2026-12-16")
    second = new_round(review, "journal-revision", today="2026-12-17")
    assert first.name == "01-coauthor-check" and second.name == "02-journal-revision"
    assert (second / "tracking.csv").read_text().startswith("name,email")
    assert check_rounds(project(review)).status == PASS
    with pytest.raises(ValueError):
        new_round(review, "Bad Slug")


def test_round_without_tracking_fails(review):
    folder = new_round(review, "check")
    (folder / "tracking.csv").unlink()
    assert check_rounds(project(review)).status == FAIL


def test_local_only_repository_is_fine(review):
    assert check_private_remote(project(review)).status == PASS
