# src/airoh/paper.py
"""📄 A paper hub: an article, plus the components it reads, each pinned to a commit.

A paper hub is a repository that holds one article and nothing it computes.
Every analysis lives in its own repository (an airoh project, typically), and
the hub records which commit of each one the article was written against.
The registry is the ``components:`` block of the hub's invoke.yaml::

    data_dir: data
    component_runner: uv run invoke
    handbook: {url: ../my-study.handbook.git, commit: 1a2b3c…, path: handbook}
    review:   {url: ../my-study.paper.review.git, path: review}
    components:                       # ordered: run in this order
      demo: {url: https://github.com/org/demo.git, commit: 4d5e6f…}
      raw:  {url: https://github.com/org/raw.git, commit: 7a8b9c…, tasks: false}

- Each component is cloned to ``<data_dir>/<name>`` and checked out at its pin.
  ``tasks: false`` marks a plain data repository: cloned, never invoked.
- The handbook (always present in a paper project) and the review repository
  (optional, private) are cloned the same way, to their own ``path``. They are
  never exported to NeuroLibre and never invoked.
- A URL starting with ``../`` is resolved against the hub's own ``origin``, the
  way git resolves relative submodule URLs, so a private companion is fetched
  with the same protocol and account as the hub.

There are no git submodules: the pin is a line of invoke.yaml, moved by
``bump_component`` and attested by ``component_status``. Gathering is still
separate from reproducing — ``fetch_component`` clones, the component's own
``invoke run`` computes, and building the article reads what is on disk.
"""

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from invoke import Exit

#: Untracked files a component may hold that do not make it "dirty": repo2data
#: writes its cache record inside the folder it installs.
STATUS_IGNORED = ("repo2data_cache_record.json",)

_GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


@dataclass
class Component:
    """One repository the hub pins: an analysis, a data repository, or a companion."""

    name: str
    url: Optional[str]
    commit: Optional[str]
    path: str
    tasks: bool = True
    source: Optional[str] = None

    def location(self, root):
        """Absolute path of the clone (or symlink) under the hub ``root``."""
        return Path(root) / self.path


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
def load_components(config):
    """The ``components:`` registry, in declared order, as :class:`Component`."""
    data_dir = config.get("data_dir", "data")
    components = []
    for name, entry in (config.get("components") or {}).items():
        entry = dict(entry or {})
        components.append(Component(
            name=name, url=entry.get("url"), commit=_pin(entry),
            path=entry.get("path") or f"{data_dir}/{name}",
            tasks=bool(entry.get("tasks", True)), source=entry.get("source")))
    return components


def load_companion(config, key):
    """The ``handbook:`` or ``review:`` entry as a :class:`Component`, or None."""
    entry = config.get(key)
    if not entry:
        return None
    entry = dict(entry)
    return Component(name=key, url=entry.get("url"), commit=_pin(entry),
                     path=entry.get("path", key), tasks=False,
                     source=entry.get("source"))


def _pin(entry):
    commit = entry.get("commit")
    return str(commit) if commit else None


def select_components(components, selector):
    """The components named by ``selector``: None/empty → none, ``all`` → every one.

    An unknown name is an error that lists the valid ones: a typo must not
    silently select nothing.
    """
    if not selector:
        return []
    names = [name.strip() for name in str(selector).split(",") if name.strip()]
    if names == ["all"]:
        return list(components)
    by_name = {component.name: component for component in components}
    unknown = [name for name in names if name not in by_name]
    if unknown:
        valid = ", ".join(by_name) or "(none declared)"
        raise Exit(f"❌ Unknown component(s): {', '.join(unknown)}. "
                   f"Valid names: {valid}, or 'all'.", code=1)
    return [by_name[name] for name in names]


# --------------------------------------------------------------------------- #
# Git
# --------------------------------------------------------------------------- #
def git(args, cwd, check=True):
    """Run git non-interactively in ``cwd``; return stripped stdout (or None)."""
    result = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                            text=True, stdin=subprocess.DEVNULL, env=_GIT_ENV)
    if result.returncode != 0:
        if check:
            raise RuntimeError(f"git {' '.join(args)} failed in {cwd}:\n"
                               f"{result.stderr.strip()}")
        return None
    return result.stdout.strip()


def resolve_url(root, url):
    """Resolve a ``../name.git`` URL against the hub's ``origin``, like git does.

    Without an ``origin`` the URL is a filesystem path relative to the hub.
    Absolute URLs and paths are returned unchanged.
    """
    if not url or not url.startswith(("../", "./")):
        return url
    # The raw config value: `remote get-url` applies `insteadOf` rewrites, and
    # the companion must be fetched the way the hub's URL is written.
    origin = git(["config", "--get", "remote.origin.url"], root, check=False)
    if not origin:
        return _local_repository(Path(root) / url)
    base, relative = origin.rstrip("/"), url
    while relative.startswith(("../", "./")):
        if relative.startswith("../"):
            base = re.split(r"[/:](?=[^/:]*$)", base)[0]
            relative = relative[3:]
        else:
            relative = relative[2:]
    separator = ":" if re.match(r"^[^/]+@[^/:]+$", base) else "/"
    if "://" not in base and separator == "/" and not re.match(r"^[^/]+@", base):
        return _local_repository(Path(base) / relative)  # origin is a local path
    return f"{base}{separator}{relative}"


def _local_repository(path):
    """A local repository path; ``x.git`` falls back to a working clone ``x``."""
    path = Path(path).resolve()
    if not path.exists() and path.suffix == ".git" and path.with_suffix("").exists():
        path = path.with_suffix("")
    return str(path)


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
def fetch_component(root, component, source=None, strict=True):
    """Make ``component`` available under ``root``: symlink, clone at its pin, or no-op.

    - already present (a clone or a symlink): nothing is done — a later pin
      move is applied by ``bump``/``status``, never by silently resetting work;
    - ``source`` (or the entry's ``source:``) given: symlink to that clone;
    - else ``git clone`` the URL and check out the pinned commit (detached).

    With ``strict=False`` a clone that fails (no access to a private
    companion, say) warns and returns False instead of raising.
    """
    dest = component.location(root)
    if dest.is_symlink() or dest.exists():
        print(f"🫧 Skipping {component.name}: {component.path} already present.")
        return True
    source = source or component.source
    if source:
        return _link(dest, source, component)
    if not component.url:
        raise Exit(f"❌ {component.name} has no url and no source.", code=1)
    return _clone(root, dest, component, strict)


def _link(dest, source, component):
    source_path = Path(source).expanduser().resolve()
    if not source_path.exists():
        raise Exit(f"❌ Source for {component.name} does not exist: {source_path}", code=1)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(source_path)
    print(f"🔗 Linked {component.path} -> {source_path}")
    return True


def _clone(root, dest, component, strict):
    url = resolve_url(root, component.url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        git(["clone", "--quiet", url, str(dest)], root)
        if component.commit:
            git(["-c", "advice.detachedHead=false", "checkout", "--quiet",
                 component.commit], dest)
    except RuntimeError as error:
        if dest.exists() and not dest.is_symlink():
            shutil.rmtree(dest)
        if strict:
            raise Exit(f"❌ Could not fetch {component.name}: {error}", code=1)
        print(f"⚠️  Could not fetch {component.name} (no access?), skipping: "
              f"{str(error).splitlines()[-1]}")
        return False
    pin = component.commit[:7] if component.commit else "default branch"
    print(f"✅ Cloned {component.name} into {component.path} at {pin}")
    return True


# --------------------------------------------------------------------------- #
# Invoking a component's own tasks
# --------------------------------------------------------------------------- #
def invoke_component(root, component, task_args, runner="uv run invoke"):
    """Run one of the component's own invoke tasks, inside its folder.

    ``VIRTUAL_ENV`` is removed from the environment: the hub's virtualenv
    must not leak into the component, which has its own.
    """
    if not component.tasks:
        print(f"🫧 {component.name} has no tasks (tasks: false), skipping.")
        return
    location = component.location(root)
    if not location.is_dir():
        raise Exit(f"❌ {component.name} is not fetched: run `invoke fetch` first.",
                   code=1)
    command = shlex.split(runner) + list(task_args)
    environment = {key: value for key, value in os.environ.items()
                   if key != "VIRTUAL_ENV"}
    print(f"▶️  {component.name}: {' '.join(command)}")
    result = subprocess.run(command, cwd=str(location), env=environment,
                            stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise Exit(f"❌ {component.name}: `{' '.join(command)}` failed "
                   f"(exit {result.returncode}).", code=result.returncode)


def run_components(root, components, runner, force=False):
    """``invoke run`` (``--force`` passed down) in each component, in order."""
    for component in components:
        invoke_component(root, component, ["run", "--force"] if force else ["run"],
                         runner)


# --------------------------------------------------------------------------- #
# Status, bump, clean
# --------------------------------------------------------------------------- #
def component_status(root, component):
    """Where a clone stands against its pin, as a dict.

    Keys: ``present``, ``linked``, ``pinned``, ``head``, ``at_pin``, ``dirty``
    (uncommitted changes, ignoring :data:`STATUS_IGNORED`), ``pushed`` (HEAD
    is contained in a remote-tracking branch).
    """
    location = component.location(root)
    status = {"name": component.name, "path": component.path,
              "present": location.is_dir(), "linked": location.is_symlink(),
              "pinned": component.commit, "head": None, "at_pin": None,
              "dirty": None, "pushed": None}
    if not status["present"] or git(["rev-parse", "--git-dir"], location,
                                     check=False) is None:
        return status
    head = git(["rev-parse", "HEAD"], location)
    porcelain = git(["status", "--porcelain"], location).splitlines()
    status["head"] = head
    status["at_pin"] = bool(component.commit) and head.startswith(component.commit)
    status["dirty"] = any(not line.endswith(STATUS_IGNORED) for line in porcelain)
    remotes = git(["branch", "-r", "--contains", head], location, check=False)
    status["pushed"] = bool(remotes)
    return status


def format_status(status):
    """One line of ``invoke status`` output."""
    if not status["present"]:
        return f"⬜ {status['name']:<16} not fetched ({status['path']})"
    pin = status["pinned"][:7] if status["pinned"] else "none   "
    head = (status["head"] or "?")[:7]
    flags = []
    if status["head"] is None:
        flags.append("not a git repository")
    else:
        if not status["pinned"]:
            flags.append(f"unpinned by design, at {head}")
        elif not status["at_pin"]:
            flags.append(f"HEAD {head} ≠ pin")
        if status["dirty"]:
            flags.append("uncommitted changes")
        if not status["pushed"]:
            flags.append("HEAD not pushed")
    benign = ("unpinned by design",)
    icon = "✅" if all(flag.startswith(benign) for flag in flags) else "⚠️ "
    text = "; ".join(flags) or "at pin, clean"
    if status["linked"]:
        text += " (symlink)"
    return f"{icon} {status['name']:<16} pin {pin}  {text}"


def bump_component(root, invoke_yaml, component):
    """Move the pin of ``component`` in ``invoke_yaml`` to its clone's HEAD.

    Refuses a dirty clone, or a HEAD that no remote has: a pin must name a
    commit a collaborator (and NeuroLibre) can fetch. The edit replaces the
    old commit string in place, so comments and layout of invoke.yaml survive.
    Returns the new commit.
    """
    status = component_status(root, component)
    if status["head"] is None:
        raise Exit(f"❌ {component.name} is not fetched.", code=1)
    if status["dirty"]:
        raise Exit(f"❌ {component.name} has uncommitted changes: commit and push first.",
                   code=1)
    if not status["pushed"]:
        raise Exit(f"❌ {component.name}: HEAD {status['head'][:7]} is on no remote "
                   "branch: push it first.", code=1)
    if status["at_pin"]:
        print(f"🫧 {component.name} is already pinned at {status['head'][:7]}.")
        return status["head"]
    text = Path(invoke_yaml).read_text()
    if not component.commit or text.count(component.commit) != 1:
        raise Exit(f"❌ Cannot find a unique `commit: {component.commit}` for "
                   f"{component.name} in {invoke_yaml}: edit it by hand.", code=1)
    Path(invoke_yaml).write_text(text.replace(component.commit, status["head"]))
    print(f"📌 {component.name}: {component.commit[:7]} → {status['head'][:7]}")
    return status["head"]


def remove_clone(root, component):
    """Remove a component's clone, refusing one that holds unsaved work.

    A symlink is only unlinked: the checkout it points to is not touched.
    """
    location = component.location(root)
    if location.is_symlink():
        location.unlink()
        print(f"🧹 Unlinked {component.path}")
        return
    if not location.exists():
        print(f"🫧 {component.path} not present.")
        return
    status = component_status(root, component)
    if status["dirty"] or (status["head"] and not status["pushed"]):
        raise Exit(f"❌ Refusing to remove {component.path}: it has uncommitted or "
                   "unpushed work. Save it, or delete the folder yourself.", code=1)
    shutil.rmtree(location)
    print(f"🧹 Removed {component.path}")


# --------------------------------------------------------------------------- #
# The article
# --------------------------------------------------------------------------- #
def build_paper(c, execute=True):
    """Build the article to ``_build/html`` with Jupyter Book 2 (MyST).

    Executes the pages (``{eval}`` and figures come from committed tables)
    one at a time (``--execute-parallel 1``), each with ``OMP_NUM_THREADS=1``,
    so a page cannot oversubscribe the machine. A page that fails makes the
    build exit non-zero, and the task with it.
    """
    command = "jupyter book build --html"
    if execute:
        command += " --execute --execute-parallel 1"
    c.run(command, env={"OMP_NUM_THREADS": "1"})
    print("✅ Article built in _build/html")


def clean_paper(root="."):
    """Remove the MyST build folder (``_build/``)."""
    build = Path(root) / "_build"
    if build.exists():
        shutil.rmtree(build)
        print("🧹 Removed _build/")
    else:
        print("🫧 _build/ not present.")
