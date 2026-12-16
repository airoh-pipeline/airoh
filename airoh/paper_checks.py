# src/airoh/paper_checks.py
"""🔍 The checks a paper hub adds to ``invoke verify``.

A hub reuses the generic checks of :mod:`airoh.verify` (task list, doc paths,
config keys, tracked sizes, lint) and adds four of its own:

- ``components``    every component is cloned, at its pin and clean, and a
                    component with tasks exposes ``fetch``, ``run``, ``clean``;
- ``article``       the article exists, and every ``data/…`` file it reads is
                    committed in its component;
- ``handbook_link`` the handbook's log agrees with the pins;
- ``privacy``       nothing from the private review repository leaked into a
                    tracked file of the (public) hub.

:data:`HUB_CHECKS` is the full list a hub's ``verify`` task passes to
:func:`airoh.verify.verify_with`.
"""

import csv
import re
from pathlib import Path

from airoh import handbook as hb
from airoh.paper import component_status, git, load_companion, load_components
from airoh.verify import (
    FAIL,
    WARN,
    Finding,
    _git_tracked_files,
    _ok,
    _skip,
    check_config_keys,
    check_dependencies,
    check_doc_paths,
    check_lint,
    check_task_list,
    check_tracked_size,
    task_names,
)

#: Tasks a component must define for the hub to drive it.
COMPONENT_TASKS = ("fetch", "run", "clean")

#: Feedback quotes shorter than this are too generic to search for.
MIN_QUOTE_CHARS = 25

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


# --------------------------------------------------------------------------- #
# components
# --------------------------------------------------------------------------- #
def check_components(project):
    """Every component is fetched, pinned, at its pin, and drivable."""
    components = load_components(project.config)
    if not components:
        return Finding("components", WARN, "no components declared in invoke.yaml", [])
    failures, warnings = [], []
    for component in components:
        failures += _component_failures(project, component)
        warnings += _component_warnings(project, component)
    if failures:
        return Finding("components", FAIL, "components and their pins disagree",
                       failures + warnings)
    if warnings:
        return Finding("components", WARN, "components are not all fetched and clean",
                       warnings)
    return _ok("components", f"{len(components)} component(s) at their pin")


def _component_failures(project, component):
    if not component.commit:
        return [f"{component.name}: no `commit:` pin in invoke.yaml"]
    status = component_status(project.root, component)
    failures = []
    if status["head"] and not status["at_pin"]:
        failures.append(f"{component.name}: checked out at {status['head'][:7]}, pinned "
                        f"at {component.commit[:7]} — `invoke bump` or check out the pin")
    tasks_file = component.location(project.root) / "tasks.py"
    if component.tasks and status["present"]:
        defined = task_names(tasks_file) or []
        missing = [name for name in COMPONENT_TASKS if name not in defined]
        if missing:
            failures.append(f"{component.name}: tasks.py lacks {', '.join(missing)} "
                            "(or mark it `tasks: false`)")
    return failures


def _component_warnings(project, component):
    status = component_status(project.root, component)
    if not status["present"]:
        return [f"{component.name}: not fetched — run `invoke fetch`"]
    warnings = []
    if status["dirty"]:
        warnings.append(f"{component.name}: uncommitted changes in {component.path}")
    if status["head"] and not status["pushed"]:
        warnings.append(f"{component.name}: HEAD is on no remote branch")
    return warnings


# --------------------------------------------------------------------------- #
# article
# --------------------------------------------------------------------------- #
def check_article(project):
    """The article exists, and every `data/…` file it reads is committed in its component.

    The article is built (by `invoke run`, and by the hub's GitHub Actions
    workflow) from components that were fetched, never run: a table a
    component computes but does not commit is absent there.
    """
    paper_dir = project.root / project.config.get("paper_dir", "paper")
    failures = []
    if not (project.root / "myst.yml").is_file():
        failures.append("myst.yml is missing")
    if not _pages(paper_dir):
        failures.append(f"no page (.md or .ipynb) in {paper_dir.name}/")
    hard, soft = _data_paths(project, paper_dir)
    failures += hard
    if failures:
        return Finding("article", FAIL, "the article cannot be built as it stands",
                       failures + soft)
    if soft:
        return Finding("article", WARN, "the article reads data that may be absent", soft)
    return _ok("article", "every data file the article reads is committed in its component")


def _pages(paper_dir):
    """The article's sources: pages, and the reader modules next to them."""
    if not paper_dir.is_dir():
        return []
    return sorted(path for pattern in ("*.md", "*.ipynb", "*.py")
                  for path in paper_dir.rglob(pattern) if path.is_file())


def _data_paths(project, paper_dir):
    """``data/…`` paths quoted in the article that are missing: (hard, soft)."""
    data_dir = project.config.get("data_dir", "data")
    hard, soft = [], []
    for page in _pages(paper_dir):
        for path in sorted(set(re.findall(rf"\b{data_dir}/[\w./-]+[\w]", page.read_text()))):
            component = path.split("/")[1]
            relative = page.relative_to(project.root)
            if (project.root / path).exists():
                if not _tracked_in(project.root / data_dir / component, path):
                    soft.append(f"{relative}: {path} exists but is not committed in "
                                f"{component} — the published build fetches components "
                                "without running them, so commit this table there")
                continue
            if (project.root / data_dir / component).is_dir():
                hard.append(f"{relative}: {path} does not exist in the fetched component")
            else:
                soft.append(f"{relative}: {path} (component not fetched)")
    return hard, soft


def _tracked_in(component_root, hub_relative_path):
    """Whether git tracks the file in its component (True if undecidable)."""
    inside = Path(*Path(hub_relative_path).parts[2:])
    listed = git(["ls-files", "--", str(inside)], component_root, check=False)
    return listed is None or bool(listed)


# --------------------------------------------------------------------------- #
# handbook_link
# --------------------------------------------------------------------------- #
def check_handbook_link(project):
    """The handbook's run log names real commits, and covers the pinned work."""
    handbook = load_companion(project.config, "handbook")
    if handbook is None:
        return Finding("handbook_link", FAIL, "no `handbook:` entry in invoke.yaml", [])
    root = handbook.location(project.root)
    if not (root / "index.md").is_file():
        return Finding("handbook_link", WARN, "handbook not fetched — run `invoke fetch`", [])
    components = load_components(project.config)
    repositories = [project.root] + [c.location(project.root) for c in components
                                     if c.location(project.root).is_dir()]
    failures = [f"handbook/runs/{entry}: commit `{commit}` is in no repository here"
                for entry, commits in hb.run_commits(root).items() for commit in commits
                if not any(_has_commit(repo, commit) for repo in repositories)]
    warnings = _freshness_warnings(project, root, components)
    if failures:
        return Finding("handbook_link", FAIL, "the handbook's log and the pins disagree",
                       failures + warnings)
    if warnings:
        return Finding("handbook_link", WARN, "the handbook may be behind the pins", warnings)
    return _ok("handbook_link", "the handbook's log covers the pinned components")


def _has_commit(repository, commit):
    return git(["cat-file", "-e", f"{commit}^{{commit}}"], repository, check=False) is not None


def _freshness_warnings(project, handbook_root, components):
    updated = hb.last_update(handbook_root)
    logged = hb.logged_text(handbook_root)
    warnings = []
    for component in components:
        location = component.location(project.root)
        if component.name not in logged and Path(component.url or "").stem not in logged:
            warnings.append(f"{component.name}: named in no decision record or run entry")
        if not component.commit or not location.is_dir() or updated is None:
            continue
        committed = git(["log", "-1", "--format=%cs", component.commit], location, check=False)
        if committed and updated < committed and component.commit[:7] not in logged:
            warnings.append(f"{component.name}: pinned commit {component.commit[:7]} "
                            f"({committed}) is newer than the handbook's last update "
                            f"({updated}) and no entry names it")
    return warnings


# --------------------------------------------------------------------------- #
# privacy
# --------------------------------------------------------------------------- #
def check_privacy(project):
    """No address or reviewer quote from review/ appears in a tracked hub file.

    Only runs where review/ is cloned (never in public CI). Reports where a
    leak is and which private file it comes from, never the leaked text. An
    address that is public on purpose (the corresponding author's, in
    myst.yml) is listed under ``verify: privacy_allow:``.
    """
    review = load_companion(project.config, "review")
    if review is None or not review.location(project.root).is_dir():
        return _skip("privacy", "review/ not cloned here")
    allowed = set((project.config.get("verify") or {}).get("privacy_allow") or [])
    secrets = {secret: origin for secret, origin
               in private_strings(review.location(project.root)).items()
               if secret not in allowed}
    tracked = _git_tracked_files(project.root)
    if tracked is None:
        return _skip("privacy", "not a git repository")
    leaks = []
    for name in tracked:
        try:
            text = (project.root / name).read_text()
        except (OSError, UnicodeDecodeError):
            continue
        leaks += [f"{name}: contains {origin}" for secret, origin in secrets.items()
                  if secret in text]
    if leaks:
        return Finding("privacy", FAIL, "private review content in a tracked hub file", leaks)
    return _ok("privacy", f"{len(secrets)} private string(s) absent from tracked files")


def private_strings(review_root):
    """``{string: where it comes from}`` for every address and long quote in review/."""
    review_root = Path(review_root)
    secrets = {}
    for sheet in sorted(review_root.rglob("*.csv")):
        relative = sheet.relative_to(review_root)
        with open(sheet, newline="") as handle:
            for row_number, row in enumerate(csv.DictReader(handle), start=2):
                for column, value in row.items():
                    value = (value or "").strip()
                    for address in EMAIL.findall(value):
                        secrets[address] = f"an address from review/{relative}:{row_number}"
                    if column == "quote" and len(value) >= MIN_QUOTE_CHARS:
                        label = row.get("id") or f"line {row_number}"
                        secrets[value] = f"the quote of review/{relative} {label}"
    return secrets


#: Every check of a paper hub, in report order.
HUB_CHECKS = (
    check_components,
    check_article,
    check_handbook_link,
    check_privacy,
    check_task_list,
    check_dependencies,
    check_doc_paths,
    check_config_keys,
    check_tracked_size,
    check_lint,
)
