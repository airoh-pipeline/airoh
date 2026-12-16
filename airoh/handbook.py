# src/airoh/handbook.py
"""📓 Structure checks for a study handbook: decision records and the log of runs.

A handbook is the memory of a study: numbered decision records that are never
rewritten, one page per run, and a home page whose status says how current it
is. Its value depends on the log being complete and well-formed, which nothing
enforces unless it is checked. These checks run **in the handbook itself**
(``invoke verify`` there); a paper hub only adds the checks that need both
repositories (see ``airoh.paper_checks.check_handbook_link``).

Layout read here (the ``airoh-handbook`` template)::

    index.md                    contains a `**Last update:** YYYY-MM-DD` line
    decisions/index.md          one row per record, linking NNNN-slug.md
    decisions/NNNN-slug.md      title `# NNNN. …`, a | Status | Date | table,
                                sections DECISION_SECTIONS
    runs/index.md               one row per entry, linking YYYY-MM-DD-slug.md
    runs/YYYY-MM-DD-slug.md     title `# YYYY-MM-DD. …`, a
                                | Status | Dates | Machine | Code | table,
                                sections RUN_SECTIONS

Limits are configurable under ``handbook:`` in the handbook's invoke.yaml
(``min_section_words``, ``max_record_words``).
"""

import re
from pathlib import Path

from airoh.verify import (
    FAIL,
    WARN,
    Finding,
    _ok,
    _skip,
    check_doc_paths,
    check_lint,
    check_task_list,
    check_tracked_size,
)

DECISION_SECTIONS = ("Context", "Decision", "Consequences", "Alternatives considered",
                     "Pages affected")
RUN_SECTIONS = ("Goal", "What was run", "Outcome", "Problems met", "What is left")
RUN_STATUSES = ("Running", "Done", "Failed", "Abandoned")
DATE = r"\d{4}-\d{2}-\d{2}"
MIN_SECTION_WORDS = 10    # below this a section is a stub, not a record
MAX_RECORD_WORDS = 1000   # above this a record is no longer concise

_RUN_HEADER = re.compile(r"\| Status \| Dates \| Machine \| Code \|\n\|[-| ]+\|\n"
                         r"\| (.+?) \| (.+?) \| (.+?) \| (.+?) \|\n")


def _limits(project):
    settings = project.config.get("handbook") or {}
    return (settings.get("min_section_words", MIN_SECTION_WORDS),
            settings.get("max_record_words", MAX_RECORD_WORDS))


# --------------------------------------------------------------------------- #
# Reading the handbook
# --------------------------------------------------------------------------- #
def split_sections(text):
    """``{heading: body}`` for the ``##`` sections of a page."""
    parts = re.split(r"^## +(.+)$", text, flags=re.MULTILINE)
    return {parts[i].strip(): parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def decision_records(root):
    return sorted((Path(root) / "decisions").glob("[0-9][0-9][0-9][0-9]-*.md"))


def run_entries(root):
    return sorted((Path(root) / "runs").glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-*.md"))


def run_commits(root):
    """``{entry filename: [commits named in its Code cell]}``."""
    commits = {}
    for path in run_entries(root):
        header = _RUN_HEADER.search(path.read_text())
        commits[path.name] = (re.findall(r"`([0-9a-f]{7,40})`", header.group(4))
                              if header else [])
    return commits


def last_update(root):
    """The ``**Last update:** YYYY-MM-DD`` date of the home page, or None."""
    try:
        home = (Path(root) / "index.md").read_text()
    except OSError:
        return None
    match = re.search(rf"\*\*Last update:\*\* ({DATE})", home)
    return match.group(1) if match else None


def logged_text(root):
    """All decision records and run entries, concatenated (to search for a name)."""
    pages = [*decision_records(root), *run_entries(root)]
    return "\n".join(page.read_text() for page in pages)


def _broken_links(path, text):
    return [target for target in re.findall(r"\]\(([^)#]+?)(?:#[^)]*)?\)", text)
            if "://" not in target and not target.startswith("mailto:")
            and not (path.parent / target).exists()]


def _index_rows(index_path, pattern):
    try:
        return set(re.findall(pattern, index_path.read_text()))
    except OSError:
        return None


def _index_mismatch(folder, pages, listed):
    failures = [f"{folder}/index.md: no row for {page.name}"
                for page in pages if page.name not in listed]
    failures += [f"{folder}/index.md: row for {name}, which does not exist"
                 for name in sorted(listed - {page.name for page in pages})]
    return failures


# --------------------------------------------------------------------------- #
# One page
# --------------------------------------------------------------------------- #
def record_problems(path, min_words=MIN_SECTION_WORDS, max_words=MAX_RECORD_WORDS):
    """``(failures, warnings, date)`` for one decision record."""
    failures, warnings = [], []
    text = path.read_text()
    name = f"decisions/{path.name}"
    if not re.match(rf"# {path.name[:4]}\. \S", text):
        failures.append(f"{name}: the title does not start with `# {path.name[:4]}. `")
    header = re.search(rf"\| Status \| Date \|\n\|[-| ]+\|\n\| (.+?) \| ({DATE}) \|", text)
    if header is None:
        failures.append(f"{name}: no `| Status | Date |` table with a YYYY-MM-DD date")
    sections = split_sections(text)
    for section in DECISION_SECTIONS:
        body = sections.get(section)
        if body is None:
            failures.append(f"{name}: section `## {section}` is missing")
        elif section == "Pages affected":
            if "](" not in body:
                failures.append(f"{name}: section `## Pages affected` links to no page")
        elif len(body.split()) < min_words:
            failures.append(f"{name}: section `## {section}` has fewer than {min_words} words")
    failures += [f"{name}: link to `{target}` does not resolve"
                 for target in _broken_links(path, text)]
    if len(text.split()) > max_words:
        warnings.append(f"{name}: {len(text.split())} words, over the limit of {max_words}")
    return failures, warnings, header.group(2) if header else None


def run_problems(path, min_words=MIN_SECTION_WORDS, max_words=MAX_RECORD_WORDS):
    """``(failures, warnings)`` for one run entry. Commits are checked by the hub."""
    failures, warnings = [], []
    text = path.read_text()
    name = f"runs/{path.name}"
    if not text.startswith(f"# {path.name[:10]}. "):
        failures.append(f"{name}: the title does not start with `# {path.name[:10]}. `")
    header = _RUN_HEADER.search(text)
    if header is None:
        failures.append(f"{name}: no `| Status | Dates | Machine | Code |` table")
    else:
        status, dates, _, code = header.groups()
        if not status.startswith(RUN_STATUSES):
            failures.append(f"{name}: status `{status}` is not one of {', '.join(RUN_STATUSES)}")
        if not re.match(DATE, dates):
            failures.append(f"{name}: the dates do not start with YYYY-MM-DD")
        if not re.search(r"`[0-9a-f]{7,40}`", code):
            failures.append(f"{name}: the Code cell names no commit")
    sections = split_sections(text)
    for section in RUN_SECTIONS:
        words = len(sections.get(section, "").split())
        if not words:
            failures.append(f"{name}: section `## {section}` is missing or empty")
        elif section in RUN_SECTIONS[:2] and words < min_words:
            failures.append(f"{name}: section `## {section}` has fewer than {min_words} words")
    failures += [f"{name}: link to `{target}` does not resolve"
                 for target in _broken_links(path, text)]
    if len(text.split()) > max_words:
        warnings.append(f"{name}: {len(text.split())} words, over the limit of {max_words}")
    return failures, warnings


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
def _finding(check, failures, warnings, ok_message, fail_message):
    if failures:
        return Finding(check, FAIL, fail_message, failures + warnings)
    if warnings:
        return Finding(check, WARN, "within the rules, with warnings", warnings)
    return _ok(check, ok_message)


def check_decisions(project):
    """Decision records are numbered 1..N, indexed, complete and linked."""
    folder = project.root / "decisions"
    listed = _index_rows(folder / "index.md", r"\]\((\d{4}-[^)]+\.md)\)")
    if listed is None:
        return _skip("decisions", "no decisions/index.md")
    min_words, max_words = _limits(project)
    records = decision_records(project.root)
    numbers = [int(path.name[:4]) for path in records]
    failures, warnings = [], []
    if numbers != list(range(1, len(numbers) + 1)):
        failures.append(f"decisions: numbers are not 1..{len(numbers)}: {numbers}")
    failures += _index_mismatch("decisions", records, listed)
    for path in records:
        record_failures, record_warnings, _ = record_problems(path, min_words, max_words)
        failures += record_failures
        warnings += record_warnings
    return _finding("decisions", failures, warnings, f"{len(records)} record(s) well-formed",
                    "the decision log breaks its own rules")


def check_runs(project):
    """Run entries are indexed and complete."""
    folder = project.root / "runs"
    listed = _index_rows(folder / "index.md", rf"\]\(({DATE}-[^)]+\.md)\)")
    if listed is None:
        return _skip("runs", "no runs/index.md")
    min_words, max_words = _limits(project)
    entries = run_entries(project.root)
    failures, warnings = _index_mismatch("runs", entries, listed), []
    for path in entries:
        entry_failures, entry_warnings = run_problems(path, min_words, max_words)
        failures += entry_failures
        warnings += entry_warnings
    return _finding("runs", failures, warnings, f"{len(entries)} run entr(ies) well-formed",
                    "the log of runs breaks its own rules")


def check_home(project):
    """The home page has a Last update date, not older than the latest record."""
    if not (project.root / "index.md").is_file():
        return Finding("home", FAIL, "index.md is missing", [])
    updated = last_update(project.root)
    if updated is None:
        return Finding("home", FAIL, "index.md has no `**Last update:** YYYY-MM-DD` line", [])
    dates = [date for *_, date in (record_problems(path) for path in
                                   decision_records(project.root)) if date]
    if dates and updated < max(dates):
        return Finding("home", FAIL, "the status is older than the decision log",
                       [f"last update {updated} < latest record {max(dates)}"])
    return _ok("home", f"last update {updated}")


#: Every check of a handbook, in report order.
HANDBOOK_CHECKS = (
    check_home,
    check_decisions,
    check_runs,
    check_task_list,
    check_doc_paths,
    check_tracked_size,
    check_lint,
)
