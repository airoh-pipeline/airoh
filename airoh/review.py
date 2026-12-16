# src/airoh/review.py
"""🔒 Checks and scaffolding for a private paper-review repository.

A review repository holds what a paper hub must never publish: co-author
addresses, the emails sent, raw reviewer comments, submission paperwork. It
works across rounds (a co-author check, an internal review, a journal
revision…), and keeps one feedback log for all of them::

    README.md                  what is private and why; the table of rounds
    rounds/NN-slug/README.md   one folder per round: dates, deadline, what was asked
    rounds/NN-slug/tracking.csv   one row per person: reached, replied, approved
    rounds/NN-slug/emails/     emails sent, with recipients
    rounds/NN-slug/imports/    raw artefacts received
    feedback/feedback_log.csv  every piece of feedback; ids R<round>-<nnn>
    feedback/README.md         column definitions and allowed values

Public repositories only ever cite a row id (``R2-014``), never a quote or an
address. The hub's ``privacy`` check enforces that from the other side.
"""

import csv
import datetime
import re
import shutil
import subprocess
from pathlib import Path

from airoh.verify import (
    FAIL,
    WARN,
    Finding,
    _ok,
    _skip,
    check_doc_paths,
    check_task_list,
    check_tracked_size,
)

FEEDBACK_FILE = "feedback/feedback_log.csv"
FEEDBACK_COLUMNS = ("id", "round", "date_received", "channel", "reviewer", "location",
                    "quote", "type", "decision", "rationale", "action_taken", "issue",
                    "commit_or_pr", "status", "replied", "reply_date")
#: Allowed values of the enumerated columns; an empty cell is always allowed.
ALLOWED = {
    "channel": {"gdoc-comment", "gdoc-suggestion", "email", "github-pr", "github-issue",
                "meeting", "journal-review"},
    "type": {"error", "missing-ref", "suggestion", "question", "praise", "metadata-update"},
    "decision": {"accepted", "accepted-modified", "declined", "discussion", "no-action"},
    "status": {"new", "triaged", "in-progress", "done", "wont-do"},
    "replied": {"n", "gdoc", "email", "github", "letter"},
}
TRACKING_COLUMNS = ("name", "email", "reached", "replied", "approved", "notes")
ROUND_FOLDER = re.compile(r"^(\d{2})-[a-z0-9][a-z0-9-]*$")
FEEDBACK_ID = re.compile(r"^R(\d+)-(\d{3})$")


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #
def round_folders(root):
    """The ``rounds/NN-slug`` folders, sorted."""
    rounds = Path(root) / "rounds"
    if not rounds.is_dir():
        return []
    return sorted(path for path in rounds.iterdir()
                  if path.is_dir() and ROUND_FOLDER.match(path.name))


def read_feedback(root):
    """Rows of the feedback log as dicts, or None if the file is absent."""
    path = Path(root) / FEEDBACK_FILE
    if not path.is_file():
        return None
    with open(path, newline="") as handle:
        return list(csv.DictReader(handle))


def feedback_row_problems(row, line):
    """Problems of one feedback row (``line`` is its line number in the file)."""
    problems = []
    match = FEEDBACK_ID.match(row.get("id") or "")
    if match is None:
        problems.append(f"line {line}: id `{row.get('id')}` is not R<round>-<nnn>")
    elif row.get("round") != match.group(1):
        problems.append(f"line {line}: id {row['id']} but round `{row.get('round')}`")
    for column, allowed in ALLOWED.items():
        value = (row.get(column) or "").strip()
        if value and value not in allowed:
            problems.append(f"line {line}: {column} `{value}` is not one of "
                            f"{', '.join(sorted(allowed))}")
    if row.get("status") == "done" and not (row.get("commit_or_pr") or row.get("rationale")):
        problems.append(f"line {line}: {row.get('id')} is done but has neither "
                        "commit_or_pr nor rationale")
    return problems


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
def check_feedback(project):
    """Feedback ids are unique and well-formed; enumerated columns hold allowed values."""
    rows = read_feedback(project.root)
    if rows is None:
        return Finding("feedback", FAIL, f"{FEEDBACK_FILE} is missing", [])
    header = list(rows[0].keys()) if rows else _header(project.root / FEEDBACK_FILE)
    problems = [f"column `{column}` is missing" for column in FEEDBACK_COLUMNS
                if column not in header]
    seen = set()
    for line, row in enumerate(rows, start=2):
        if row.get("id") in seen:
            problems.append(f"line {line}: duplicate id {row['id']}")
        seen.add(row.get("id"))
        problems += feedback_row_problems(row, line)
    if problems:
        return Finding("feedback", FAIL, "the feedback log breaks its rules", problems)
    return _ok("feedback", f"{len(rows)} feedback row(s) well-formed")


def _header(path):
    with open(path, newline="") as handle:
        return next(csv.reader(handle), [])


def check_rounds(project):
    """Rounds are numbered 01..N, each with a README and a tracking sheet, all listed."""
    folders = round_folders(project.root)
    if not folders:
        return _skip("rounds", "no rounds yet — `invoke new-round --slug …`")
    problems = []
    numbers = [int(folder.name[:2]) for folder in folders]
    if numbers != list(range(1, len(numbers) + 1)):
        problems.append(f"rounds are not numbered 1..{len(numbers)}: {numbers}")
    readme = (project.read("README.md") or "")
    for folder in folders:
        for name in ("README.md", "tracking.csv"):
            if not (folder / name).is_file():
                problems.append(f"rounds/{folder.name}/{name} is missing")
        if f"rounds/{folder.name}/" not in readme:
            problems.append(f"README.md does not list rounds/{folder.name}/")
    if problems:
        return Finding("rounds", FAIL, "the rounds are incomplete", problems)
    return _ok("rounds", f"{len(folders)} round(s) complete")


def check_private_remote(project):
    """The repository's GitHub remote is private (it holds addresses and quotes)."""
    origin = subprocess.run(["git", "config", "--get", "remote.origin.url"],
                            cwd=str(project.root), capture_output=True, text=True)
    url = origin.stdout.strip()
    if not url:
        return _ok("private_remote", "no remote: local only")
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    if match is None:
        return Finding("private_remote", WARN,
                       f"cannot tell whether {url} is private — check it by hand", [])
    if shutil.which("gh") is None:
        return Finding("private_remote", WARN, "gh is not installed: cannot confirm the "
                       f"remote {match.group(1)} is private", [])
    result = subprocess.run(["gh", "repo", "view", match.group(1), "--json", "visibility",
                             "-q", ".visibility"], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL)
    visibility = result.stdout.strip().upper()
    if result.returncode != 0 or not visibility:
        return Finding("private_remote", WARN, f"cannot read the visibility of "
                       f"{match.group(1)} (gh not logged in?)", [])
    if visibility != "PRIVATE":
        return Finding("private_remote", FAIL, f"{match.group(1)} is {visibility}: "
                       "make it private now", [])
    return _ok("private_remote", f"{match.group(1)} is private")


# --------------------------------------------------------------------------- #
# Scaffolding
# --------------------------------------------------------------------------- #
ROUND_README = """# Round {number}: {title}

| Opened | Deadline | Closed |
|---|---|---|
| {today} | YYYY-MM-DD | — |

## What was asked

Who was asked to do what, through which channel, by when.

## Tracking

[`tracking.csv`](tracking.csv): one row per person. Emails sent are in `emails/`,
artefacts received (exports, reviewer PDFs) in `imports/`. Each piece of feedback
gets a row in [`../../{feedback}`](../../{feedback}) with an id `R{round}-<nnn>`.
"""


def new_round(root, slug, title=None, today=None):
    """Create ``rounds/NN-slug/`` with the next number; list it in README.md.

    Returns the new folder. Refuses a slug that is not lowercase-with-dashes.
    """
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", slug or ""):
        raise ValueError(f"slug `{slug}` must be lowercase letters, digits and dashes")
    root = Path(root)
    number = len(round_folders(root)) + 1
    folder = root / "rounds" / f"{number:02d}-{slug}"
    today = today or datetime.date.today().isoformat()
    for sub in ("emails", "imports"):
        (folder / sub).mkdir(parents=True)
        (folder / sub / ".gitkeep").write_text("")
    (folder / "README.md").write_text(ROUND_README.format(
        number=number, title=title or slug.replace("-", " "), today=today,
        feedback=FEEDBACK_FILE, round=number))
    (folder / "tracking.csv").write_text(",".join(TRACKING_COLUMNS) + "\n")
    readme = root / "README.md"
    text = readme.read_text() if readme.is_file() else ""
    row = (f"| {number:02d} | [{title or slug}](rounds/{folder.name}/README.md) | "
           f"`rounds/{folder.name}/` | {today} |\n")
    readme.write_text(text + ("" if text.endswith("\n") or not text else "\n") + row)
    print(f"🗂️  Created rounds/{folder.name}/ and listed it in README.md")
    return folder


#: Every check of a review repository, in report order.
REVIEW_CHECKS = (
    check_private_remote,
    check_rounds,
    check_feedback,
    check_task_list,
    check_doc_paths,
    check_tracked_size,
)
