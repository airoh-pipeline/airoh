# src/airoh/datalad.py
"""Datalad-backed data retrieval: install/get subdatasets, tolerant of partial failures.

A datalad dataset is often only partly accessible — some content lives on
credentialed special remotes a given environment cannot reach. These tasks
retrieve whatever is reachable and warn (rather than abort) on the rest by
default, since a single inaccessible file must not fail a whole fetch. Pass
``strict=True`` (or ``--strict`` on the CLI) where that tolerance is wrong —
typically only in a smoke test, which must fail loudly when retrieval doesn't
work at all.

The second half of the module goes the other way: *output datasets*, the
results a project produces and keeps as datalad datasets of their own, each a
subdataset of the project, pushed to remotes declared once under ``remotes:``
(``output_datasets:`` in invoke.yaml; see `create_output_dataset`).

Requires the `datalad` CLI. Import succeeds even when it's absent — only
calling a task raises, so `invoke --list` and non-datalad projects are never
affected. Install with `pip install airoh[datalad]`.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

from invoke import task

# Some environments can reach github over HTTPS but not SSH, while a dataset's
# recorded submodule URLs are often SSH (git@github.com:...). When a first
# attempt fails we retry once, rewriting SSH github URLs to HTTPS for that
# single invocation only (no persistent change to the user's git config).
_HTTPS_OVERRIDE = "url.https://github.com/.insteadOf=git@github.com:"

# Some datalad content lives on credentialed SSH special remotes a given
# environment has no key for. Left to their defaults, git/ssh fall back to an
# interactive password prompt — which reads from stdin and, with no TTY
# attached to a non-interactive subprocess, blocks forever instead of failing.
# Forcing batch mode (no prompts) plus a bounded connect timeout makes an
# unreachable/unauthorized remote fail fast like any other inaccessible
# content, instead of hanging the whole fetch indefinitely.
_NONINTERACTIVE_ENV = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_SSH_COMMAND": (
        os.environ.get("GIT_SSH_COMMAND", "ssh")
        + " -o BatchMode=yes -o ConnectTimeout=15"
    ),
}

# Hard backstop in case some other step (not git/ssh auth) still stalls —
# generous enough for a real bulk retrieval, short enough to not hang forever.
_SUBPROCESS_TIMEOUT_SECONDS = 600

_FAILURES_FILENAME = ".fetch_failures.json"


def _require_datalad():
    if not shutil.which("datalad"):
        raise RuntimeError(
            "The 'datalad' CLI is required for airoh.datalad tasks. "
            "Install it with: pip install airoh[datalad]"
        )


def _dataset_entry(c, name):
    """Normalize a `datasets:` entry to a dict with `output_dir`, `url`, `source`.

    Accepts either a plain path string (back-compat: `{name: path}`) or a
    mapping with `output_dir`/`output_file`, `url`, and/or `source` — the
    same shape `airoh.provenance` reads (see `_asset_entries`).
    """
    datasets = c.config.get("datasets", {})
    if name not in datasets:
        raise ValueError(f"❌ Dataset '{name}' not found in invoke.yaml under 'datasets'.")

    entry = datasets[name]
    if isinstance(entry, str):
        return {"output_dir": entry, "url": None, "source": None}
    output_dir = entry.get("output_dir") or entry.get("output_file")
    if not output_dir:
        raise ValueError(f"❌ Entry for '{name}' must define 'output_dir'.")
    return {
        "output_dir": output_dir,
        "url": entry.get("url"),
        "source": entry.get("source"),
    }


def _is_datalad_dataset(root):
    root = Path(root)
    return (root / ".datalad").is_dir() or (root / ".git").exists()


def _run(extra_config, args, cwd):
    cmd = ["datalad"]
    for setting in [extra_config] if isinstance(extra_config, str) else extra_config or []:
        cmd += ["-c", setting]
    cmd += args
    try:
        return subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True,
            stdin=subprocess.DEVNULL, env=_NONINTERACTIVE_ENV,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            cmd, returncode=1, stdout=exc.stdout or "",
            stderr=(exc.stderr or "") + f"\ntimed out after {_SUBPROCESS_TIMEOUT_SECONDS}s",
        )


def _stderr_tail(result, lines=10):
    """Last `lines` lines of a failed command's stderr, indented for a warning."""
    tail = (result.stderr or "").strip().splitlines()[-lines:]
    return "".join(f"\n    {line}" for line in tail)


def datalad_get(paths, dataset_root, recursive=False, get_content=True, strict=False,
                config=()):
    """Run `datalad get` for `paths` (relative to `dataset_root`).

    With `get_content=False` only the subdataset tree (filenames) is
    installed, not the annexed content. On failure it retries once over HTTPS.
    If that also fails: by default (tolerant) it prints a warning and returns
    so the caller can proceed with whatever content is present; with
    `strict=True` it raises `RuntimeError` instead. `config` is a list of
    `key=value` settings passed to datalad for this call only (`datalad -c`).
    """
    _require_datalad()
    root = Path(dataset_root)
    config = list(config)
    if not _is_datalad_dataset(root):
        if strict:
            raise RuntimeError(f"{root} is not a Datalad dataset")
        return
    if isinstance(paths, (str, Path)):
        paths = [paths]
    args = ["get"]
    if not get_content:
        args.append("-n")
    if recursive:
        args.append("-r")
    args += [str(p) for p in paths]

    result = _run(config or None, args, root)
    if result.returncode != 0:
        result = _run(config + [_HTTPS_OVERRIDE] if config else _HTTPS_OVERRIDE, args, root)
    if result.returncode != 0:
        preview = ", ".join(str(p) for p in paths[:2])
        if strict:
            raise RuntimeError(
                f"datalad get failed for {preview} ...\n{result.stderr.strip()}"
            )
        print(
            f"⚠️  datalad get returned errors (continuing without): "
            f"{preview} ...{_stderr_tail(result)}"
        )


def update_subdataset(path, dataset_root, strict=False):
    """Advance an already-installed subdataset's pin via `datalad update --merge`.

    Only the git tree (commit pin, filenames) is refreshed — no annexed
    content is fetched, so this stays cheap even against a large derivative.
    Non-recursive: it advances only `path` itself, not any subdataset nested
    inside it. If `path` isn't installed yet (no `.git`), this is a no-op —
    `install_subdataset` handles that case instead.

    On failure it retries once over HTTPS. By default tolerant (prints a
    warning and returns) so a stale/unreachable remote never aborts the whole
    fetch; with `strict=True` it raises `RuntimeError`.
    """
    _require_datalad()
    root = Path(dataset_root) / path
    if not (root / ".git").exists():
        return
    result = _run(None, ["update", "--merge"], root)
    if result.returncode != 0:
        result = _run(_HTTPS_OVERRIDE, ["update", "--merge"], root)
    if result.returncode != 0:
        if strict:
            raise RuntimeError(
                f"datalad update --merge failed for {path}\n{result.stderr.strip()}"
            )
        print(
            f"⚠️  datalad update --merge returned errors (continuing without): "
            f"{path}{_stderr_tail(result)}"
        )


def install_subdataset(path, dataset_root, strict=False):
    """Install the subdataset at `path` (relative to `dataset_root`), no content.

    Runs `datalad get -n` rather than plain `git submodule update --init`:
    a nested subdataset (a subdataset inside another subdataset) cannot be
    reached by plain git submodule commands, which only see the top level.
    `datalad get -n` installs the intermediate dataset and the nested one in
    a single call, leaving large sibling subdatasets untouched
    (non-recursive). By default tolerant like `datalad_get` (only warns), so
    an inaccessible subdataset never aborts the whole run. With
    `strict=True` it raises if the subdataset is not actually installed
    afterwards (no `.git` at `path`).

    When the subdataset is already installed (`.git` already present at
    `path`), skips the `datalad get -n` install call (the expensive full
    install is only needed once) but still runs a lightweight
    `update_subdataset` refresh, so new upstream commits surface on every
    repeat fetch instead of only at first install.
    """
    _require_datalad()
    if (Path(dataset_root) / path / ".git").exists():
        update_subdataset(path, dataset_root, strict=strict)
        return
    datalad_get(path, dataset_root, get_content=False, strict=strict)
    if strict and not (Path(dataset_root) / path / ".git").exists():
        raise RuntimeError(
            f"subdataset {path} was not installed (no .git at "
            f"{Path(dataset_root) / path})"
        )


def ensure_dataset(dest, url=None, source=None):
    """Make a datalad dataset checkout available at `dest`: symlink, clone, or no-op.

    Mirrors `airoh.acquisition.fetch_data`'s "symlink existing data, else
    acquire it" decision, adapted for a datalad dataset:

    - if `dest` already exists (a prior symlink or clone), this is a no-op;
    - else if `source` is given, symlink `dest` to the existing checkout at
      `source` (does not run `datalad get` — un-fetched content in that
      checkout stays un-fetched; see the template's CLAUDE.md for why
      symlinking a datalad dataset only exposes what's already present);
    - else if `url` is given, `datalad clone url dest` (dataset tree only, no
      annexed content — a later `get_data`/`install_subdataset` call
      retrieves what's actually needed).

    Raises `ValueError` if neither `source` nor `url` is given and `dest`
    does not already exist.
    """
    dest_path = Path(dest)
    if dest_path.exists():
        print(f"🫧 Skipping: {dest} already exists.")
        return

    if source:
        source_path = Path(source).expanduser().resolve()
        if not source_path.exists():
            raise ValueError(f"❌ Source does not exist: {source_path}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.symlink_to(source_path)
        print(f"✅ Linked {dest} -> {source_path}.")
        return

    if url:
        _require_datalad()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["datalad", "clone", url, str(dest_path)], check=True,
                       env=_NONINTERACTIVE_ENV, timeout=_SUBPROCESS_TIMEOUT_SECONDS)
        print(f"✅ Cloned {dest} from {url} (no content fetched yet).")
        return

    raise ValueError(f"❌ {dest} does not exist and neither 'source' nor 'url' was given.")


def load_known_failures(cache_dir):
    """Return the set of (root-relative) paths that previously failed to fetch."""
    path = Path(cache_dir) / _FAILURES_FILENAME
    if not path.is_file():
        return set()
    return set(json.loads(path.read_text()))


def save_known_failures(cache_dir, failures):
    """Persist the given set of (root-relative) paths as the known failures."""
    path = Path(cache_dir) / _FAILURES_FILENAME
    path.write_text(json.dumps(sorted(failures), indent=2) + "\n")


def prefetch_pattern(dataset_root, pattern, subdir="", skip_set=(), match=None):
    """Glob `dataset_root/subdir` for `pattern`, `datalad get` what's missing.

    Generic core of a project's "fetch every small file the analysis reads"
    step. Files already present on disk are never re-requested; among the
    rest, only those whose root-relative path is not in `skip_set` (see
    `load_known_failures`) are handed to `datalad_get` as one batch.

    `match(path) -> bool` is an optional extra filter (e.g. narrow by
    subject/session) applied to every glob hit before it counts as matched.

    Returns `(already_present, newly_fetched, skipped, new_failures,
    resolved)`: counts of files already on disk and newly fetched, a count of
    files skipped because they were previously known to fail, and the sets of
    root-relative paths that newly failed or newly succeeded this call — for
    the caller to update its failure cache with `save_known_failures`.
    """
    root = Path(dataset_root)
    target_dir = root / subdir if subdir else root
    if not target_dir.is_dir():
        return 0, 0, 0, set(), set()

    matched = [p for p in target_dir.rglob(pattern) if match is None or match(p)]
    rel_paths = {p: str(p.relative_to(root)) for p in matched}
    missing = [p for p in matched if not p.is_file()]
    already_present = len(matched) - len(missing)

    to_attempt = [p for p in missing if rel_paths[p] not in skip_set]
    skipped = len(missing) - len(to_attempt)

    if to_attempt:
        datalad_get([p.relative_to(root) for p in to_attempt], root)

    newly_fetched, new_failures, resolved = 0, set(), set()
    for p in to_attempt:
        if p.is_file():
            newly_fetched += 1
            resolved.add(rel_paths[p])
        else:
            new_failures.add(rel_paths[p])

    return already_present, newly_fetched, skipped, new_failures, resolved


@task(
    help={
        "name": "Logical name of the dataset, as defined in the 'datasets' section of invoke.yaml.",
        "source": "Path to an existing checkout to symlink instead of cloning.",
    }
)
def install_dataset(c, name, source=None):
    """📦 Make a datalad dataset checkout available: symlink existing, or clone.

    Looks up `name` under `datasets` in invoke.yaml, then calls
    `ensure_dataset` with the entry's `output_dir` as `dest` and `url`. A
    `--source` argument (or the entry's own `source` key) symlinks an
    existing checkout instead of cloning — this does not run `datalad get`,
    so only content already present at `source` becomes visible.

    Examples
    --------
    ```bash
    inv datalad.install-dataset --name cneuromod
    inv datalad.install-dataset --name cneuromod --source /data/cneuromod.all
    ```
    """
    entry = _dataset_entry(c, name)
    ensure_dataset(entry["output_dir"], url=entry["url"], source=source or entry["source"])


@task(
    help={
        "name": "Logical name of the dataset, as defined in the 'datasets' section of invoke.yaml.",
        "path": "Path (relative to the dataset root) to retrieve; defaults to the whole dataset.",
        "recursive": "Recurse into nested subdatasets.",
        "strict": "Raise instead of warning if retrieval fails.",
    }
)
def get_data(c, name, path=None, recursive=False, strict=False):
    """📥 Retrieve content for a datalad dataset (or a path within it).

    Looks up `name` under `datasets` in invoke.yaml and runs `datalad get` at
    its `output_dir`, narrowed to `path` when given. Tolerant of partial
    failures by default — pass `--strict` to raise instead (e.g. in a smoke
    test, which must fail loudly when retrieval doesn't work).

    Examples
    --------
    ```bash
    inv datalad.get-data --name cneuromod
    inv datalad.get-data --name cneuromod --path sub-01/anat --strict
    ```
    """
    entry = _dataset_entry(c, name)
    target = path or "."
    datalad_get(target, entry["output_dir"], recursive=recursive, strict=strict)


@task(
    help={
        "name": "Logical name of the dataset, as defined in the 'datasets' section of invoke.yaml.",
        "strict": "Raise instead of warning if the update fails.",
    }
)
def update_dataset(c, name, strict=False):
    """🔄 Advance a dataset's pin via `datalad update --merge`.

    Looks up `name` under `datasets` in invoke.yaml and calls
    `update_subdataset` on its `output_dir`. No-op if the dataset isn't
    installed yet (no `.git`); use `install_dataset` first.

    Examples
    --------
    ```bash
    inv datalad.update-dataset --name cneuromod
    ```
    """
    entry = _dataset_entry(c, name)
    output_dir = Path(entry["output_dir"])
    update_subdataset(output_dir.name, str(output_dir.parent), strict=strict)


@task
def import_file(c, name):
    """🌐 Download a single file tracked via Datalad.

    Finds an entry under the `files` section of `invoke.yaml`, downloads the file
    if it doesn't already exist, and tracks it with Datalad.

    Parameters
    ----------
    c : invoke.Context
        The Invoke context (automatically provided when running as a task).
    name : str
        The file name key as defined under `files` in `invoke.yaml`.

    Raises
    ------
    ValueError
        If the file configuration is missing or incomplete.

    Examples
    --------
    ```bash
    inv datalad.import-file --name stimuli
    ```
    """
    _require_datalad()
    files = c.config.get("files", {})
    if name not in files:
        raise ValueError(f"❌ No file config found for '{name}' in invoke.yaml.")

    entry = files[name]
    url = entry.get("url")
    output_file = entry.get("output_file")

    if not url or not output_file:
        raise ValueError(f"❌ Entry for '{name}' must define both 'url' and 'output_file'.")

    output_path = Path(output_file)
    if output_path.exists():
        print(f"🫧 Skipping {name}: {output_file} already exists.")
        return

    c.run(f"datalad download-url -O {shlex.quote(output_file)} {shlex.quote(url)}")
    print(f"✅ Downloaded {name} to {output_file}")


# --------------------------------------------------------------------------- #
# Output datasets: what the project produces, kept outside its git history
# --------------------------------------------------------------------------- #
# A project stays light when the bulk of what it computes (recordings, videos,
# model outputs) lives in datalad datasets of its own, registered as
# subdatasets: the project then names the exact commit of every result and
# carries none of the data (YODA). Declared in invoke.yaml::
#
#     remotes:
#       elm:
#         url: ${LAB_STORE}/{name}        # a plain sibling per dataset
#       archive:
#         url: ria+ssh://${ARCHIVE_HOST}/data/ria    # one RIA store for all
#
#     output_datasets:
#       pilot02:
#         path: output_data/pilot02
#         cfg_proc: text2git              # optional `datalad create -c`
#         remotes: [elm, archive]
#
# Remotes are declared once and each dataset names the ones it uses. In a
# url, ``{name}`` is the dataset's name and ``${VAR}`` is read from the
# environment when a task needs the address: a host, a path or a user name
# that should not be published stays out of the repository. A ``ria+`` url
# makes the sibling in a RIA store; any other url or path, a plain repository.

_ENV_VARIABLE = re.compile(r"\$\{(\w+)\}")


def _output_dataset_entry(config, name):
    """Normalize an `output_datasets:` entry to `name`, `path`, `cfg_proc`, `remotes`.

    `remotes` is a list of `{name, url}` in declared order, the url as
    written but for `{name}`: environment variables are resolved later, by
    `resolve_url`, so that reading the entry never needs them.
    """
    datasets = config.get("output_datasets") or {}
    if name not in datasets:
        raise ValueError(
            f"❌ Output dataset '{name}' not found in invoke.yaml under 'output_datasets'.")
    entry = datasets[name]
    if isinstance(entry, str):
        entry = {"path": entry}
    if not entry.get("path"):
        raise ValueError(f"❌ Entry for '{name}' must define 'path'.")
    declared = config.get("remotes") or {}
    remotes = []
    for remote in entry.get("remotes") or []:
        url = (declared.get(remote) or {}).get("url")
        if not url:
            raise ValueError(
                f"❌ Remote '{remote}' of '{name}' must be declared under 'remotes' in "
                "invoke.yaml, with a 'url'.")
        remotes.append({"name": remote, "url": str(url).replace("{name}", name)})
    return {"name": name, "path": str(entry["path"]), "cfg_proc": entry.get("cfg_proc"),
            "remotes": remotes}


def resolve_url(remote, environ=None):
    """The url of `remote` with every `${VAR}` read from the environment.

    Raises `ValueError` naming the variables that are not set.
    """
    environ = os.environ if environ is None else environ
    missing = sorted({v for v in _ENV_VARIABLE.findall(remote["url"]) if not environ.get(v)})
    if missing:
        raise ValueError(
            f"❌ Remote '{remote['name']}' needs the environment variable(s) "
            f"{', '.join(missing)}.")
    return _ENV_VARIABLE.sub(lambda match: environ[match.group(1)], remote["url"])


def _is_public(remote):
    """Whether the url is written in full in invoke.yaml (no environment variable)."""
    return not _ENV_VARIABLE.search(remote["url"])


def _is_ria(remote):
    return remote["url"].startswith("ria+")


def _git(args, cwd):
    """Run git quietly; the caller reads `returncode` and `stdout`."""
    return subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)


def _datalad(args, cwd):
    """Run datalad with its output shown, no timeout (a push can be long), no prompt."""
    _require_datalad()
    result = subprocess.run(["datalad"] + args, cwd=str(cwd), stdin=subprocess.DEVNULL,
                            env=_NONINTERACTIVE_ENV)
    if result.returncode != 0:
        # The arguments may hold a resolved address: name the command only.
        raise RuntimeError(f"datalad {args[0]} failed in {cwd}")


def _remotes(dataset):
    return _git(["remote"], dataset).stdout.split()


def _recorded_commit(root, path):
    """The commit of the subdataset at `path` that the project's HEAD records, or None."""
    fields = _git(["ls-tree", "HEAD", "--", path], root).stdout.split()
    return fields[2] if len(fields) >= 3 and fields[1] == "commit" else None


def _commit_paths(root, paths, message):
    """Commit `paths` only, leaving anything else staged in the project alone."""
    _git(["add", "--"] + paths, root)
    if _git(["diff", "--cached", "--quiet", "--"] + paths, root).returncode == 0:
        return False
    result = _git(["commit", "-m", message, "--only", "--"] + paths, root)
    if result.returncode != 0:
        raise RuntimeError(f"git commit failed in {root}\n{result.stderr.strip()}")
    return True


def _ensure_remote(dataset, remote, existing=False):
    """Configure `remote` in `dataset` unless it is there already.

    `existing=False` creates the sibling (a new repository, or a new dataset
    in the RIA store). `existing=True` is for a restored clone: the sibling
    already holds the dataset and is only attached.
    """
    if remote["name"] in _remotes(dataset):
        return
    url = resolve_url(remote)
    if _is_ria(remote):
        args = ["create-sibling-ria", "-s", remote["name"]]
        args += ["--existing", "reconfigure"] if existing else ["--new-store-ok"]
        _datalad(args + [url], dataset)
    elif existing:
        _git(["remote", "add", remote["name"], url], dataset)
        _git(["fetch", remote["name"]], dataset)
    else:
        _datalad(["create-sibling", "-s", remote["name"], url], dataset)


def _record_public_url(root, entry):
    """Write where the subdataset can be cloned from into the project's .gitmodules.

    `datalad create` records `./<path>`, which only resolves next to the
    original clone. The first remote whose url is written in full in
    invoke.yaml replaces it: a plain sibling as `url`, a RIA store as
    `datalad-url` (`ria+…#<dataset id>`). A url that reads the environment is
    never written: `get_output_dataset` resolves it again instead.
    """
    dataset = Path(root) / entry["path"]
    section = f"submodule.{entry['path']}"
    for remote in entry["remotes"]:
        if not _is_public(remote):
            continue
        if _is_ria(remote):
            dataset_id = _git(["config", "-f", ".datalad/config", "datalad.dataset.id"],
                              dataset).stdout.strip()
            key, value = f"{section}.datalad-url", f"{remote['url']}#{dataset_id}"
        else:
            key = f"{section}.url"
            value = _git(["remote", "get-url", remote["name"]], dataset).stdout.strip()
        _git(["config", "-f", ".gitmodules", key, value], root)
        _commit_paths(root, [".gitmodules"],
                      f"Record the remote {remote['name']} of {entry['path']}")
        return


def make_output_dataset(root, entry):
    """Create the dataset of `entry` under `root`, register it, create its remotes.

    Every stage is skipped when already done, so the call can be repeated: the
    dataset (`datalad create`), its registration as a subdataset of the
    project (a git submodule: the project itself may be plain git), each
    remote (`create-sibling`, or `create-sibling-ria` for a `ria+` url), and
    a public remote's address in `.gitmodules`. The project gets one commit
    per stage that changed something; nothing is pushed.
    """
    root = Path(root)
    path = entry["path"]
    dataset = root / path
    for remote in entry["remotes"]:
        resolve_url(remote)  # a missing variable stops here, before anything is created
    if not (dataset / ".git").exists():
        args = ["create", "-d", "."]
        if entry["cfg_proc"]:
            args += ["-c", entry["cfg_proc"]]
        _datalad(args + [path], root)
    elif _recorded_commit(root, path) is None:
        _datalad(["save", "-d", ".", "-m", f"Register the output dataset {path}", path], root)
    for remote in entry["remotes"]:
        _ensure_remote(dataset, remote)
    _record_public_url(root, entry)


def save_output_dataset_at(root, entry, message, paths=None):
    """`datalad save` inside the dataset, then record its new commit in the project.

    With `paths` (relative to the dataset), only those are saved: another
    process may still be writing elsewhere in the dataset. The project's commit
    touches the subdataset's entry only. Returns the dataset's commit.
    """
    root = Path(root)
    dataset = root / entry["path"]
    if not (dataset / ".git").exists():
        raise RuntimeError(
            f"{entry['path']} is not created yet: run create-output-dataset first.")
    _datalad(["save", "-d", ".", "-m", message] + [str(path) for path in paths or []],
             dataset)
    head = _git(["rev-parse", "HEAD"], dataset).stdout.strip()
    _commit_paths(root, [entry["path"]], f"{entry['path']}: {message}")
    return head


def _files_missing_on(dataset, remote):
    """Annexed files present here that `remote` does not hold, or None if unknown.

    A RIA sibling keeps the files in a storage remote the push depends on, and
    is itself no annex remote: only remotes git-annex knows (a uuid) count.
    """
    depends = _git(["config", "--get-all", f"remote.{remote}.datalad-publish-depends"],
                   dataset).stdout.split()
    holders = [name for name in [remote] + depends
               if _git(["config", f"remote.{name}.annex-uuid"], dataset).stdout.strip()]
    if not holders or not shutil.which("git-annex"):
        return None
    args = ["annex", "find", "--in", "here"]
    for name in holders:
        args += ["--not", "--in", name]
    result = _git(args, dataset)
    return result.stdout.splitlines() if result.returncode == 0 else None


def output_dataset_status(root, entry):
    """What is unsaved or unpushed in an output dataset, as a list of sentences.

    Empty when the dataset is clean, the project records its HEAD, and that
    commit and every annexed file present here are on each declared remote.
    Reads the local clone only (the remote-tracking branches and git-annex's
    location log, both updated by a push): no network, and no environment
    variable. Returns None when the dataset is not installed here.
    """
    root = Path(root)
    path = entry["path"]
    dataset = root / path
    if not (dataset / ".git").exists():
        return None
    problems = []
    if _git(["status", "--porcelain"], dataset).stdout.strip():
        problems.append(f"{path} has unsaved changes: run save-output-dataset")
    head = _git(["rev-parse", "HEAD"], dataset).stdout.strip()
    recorded = _recorded_commit(root, path)
    if recorded is None:
        problems.append(f"{path} is not registered in the project: "
                        "run create-output-dataset")
    elif recorded != head:
        problems.append(f"the project records {recorded[:7]} for {path}, which is at "
                        f"{head[:7]}: run save-output-dataset")
    commit = recorded or head
    configured = _remotes(dataset)
    for remote in (r["name"] for r in entry["remotes"]):
        if remote not in configured:
            problems.append(f"{path} has no remote '{remote}': run create-output-dataset")
            continue
        branches = _git(["branch", "-r", "--contains", commit], dataset).stdout.split()
        if not any(branch.startswith(f"{remote}/") for branch in branches):
            problems.append(f"{commit[:7]} of {path} is not on '{remote}': "
                            "run push-output-dataset")
            continue
        missing = _files_missing_on(dataset, remote)
        if missing:
            problems.append(f"{len(missing)} file(s) of {path} are not on '{remote}': "
                            "run push-output-dataset")
    return problems


def restore_output_dataset(root, entry, content=False, strict=False):
    """Install the dataset of `entry` in a fresh clone of the project, from a remote.

    The declared remotes are tried in order, each resolved from the
    environment; one whose variables are not set is skipped with a note. The
    remote that answered takes its declared name in the clone and the others
    are attached, so the clone can save and push like the original. With no
    usable remote, `.gitmodules` alone is tried.
    """
    root = Path(root)
    path = entry["path"]
    dataset = root / path
    if not (dataset / ".git").exists():
        for remote in entry["remotes"]:
            try:
                url = resolve_url(remote)
            except ValueError as error:
                print(f"🫧 {error} Skipping it.")
                continue
            source = f"{url}#{{id}}" if _is_ria(remote) else url
            datalad_get(path, root, get_content=False, config=[
                f"datalad.get.subdataset-source-candidate-000airoh={source}"])
            if (dataset / ".git").exists():
                _git(["remote", "rename", "origin", remote["name"]], dataset)
                break
        else:
            datalad_get(path, root, get_content=False)
    if not (dataset / ".git").exists():
        if strict:
            raise RuntimeError(f"{path} could not be installed from any remote")
        print(f"⚠️  {path} could not be installed from any remote.")
        return
    for remote in entry["remotes"]:
        try:
            _ensure_remote(dataset, remote, existing=True)
        except (ValueError, RuntimeError) as error:
            print(f"🫧 Remote '{remote['name']}' not attached: {error}")
    if content:
        datalad_get(".", dataset, strict=strict)


def output_dataset_path(c, name):
    """Path of the output dataset `name`, for a project's run step to write into."""
    return Path(_output_dataset_entry(c.config, name)["path"])


@task(help={"name": "Name of the dataset, as declared under 'output_datasets' in invoke.yaml."})
def create_output_dataset(c, name):
    """🌱 Create an output dataset, register it in the project, create its remotes.

    Looks up `name` under `output_datasets` in invoke.yaml. Creates a datalad
    dataset at its `path`, registered as a subdataset of the project, then a
    sibling on each of its `remotes` (`url` starting with `ria+`: a RIA
    store; otherwise a plain repository over ssh or on disk). Commits the
    registration in the project. Safe to repeat; pushes nothing.

    Examples
    --------
    ```bash
    inv create-output-dataset --name pilot02
    ```
    """
    entry = _output_dataset_entry(c.config, name)
    make_output_dataset(Path.cwd(), entry)
    print(f"✅ Output dataset {name} is ready at {entry['path']}.")


@task(help={
    "name": "Name of the dataset, as declared under 'output_datasets' in invoke.yaml.",
    "message": "Commit message.",
    "path": "Save only this path of the dataset, relative to it (repeatable; default: all).",
}, iterable=["path"])
def save_output_dataset(c, name, message="Save outputs", path=None):
    """💾 Save an output dataset, and record its new commit in the project.

    `datalad save` in the dataset, then one commit in the project that moves
    the subdataset's entry and touches nothing else. With `--path`, the rest
    of the dataset is left unsaved, for example the files another process is
    still writing. Pushes nothing.

    Examples
    --------
    ```bash
    inv save-output-dataset --name pilot02 -m "Clips of sub-01"
    inv save-output-dataset --name pilot02 -m "Clips of sub-01" --path sub-01
    ```
    """
    entry = _output_dataset_entry(c.config, name)
    head = save_output_dataset_at(Path.cwd(), entry, message, paths=path)
    print(f"✅ Saved {name} at {head[:7]}.")


@task(help={
    "name": "Name of the dataset, as declared under 'output_datasets' in invoke.yaml.",
    "remote": "Push to this one of its remotes only (default: all of them).",
})
def push_output_dataset(c, name, remote=None):
    """📤 Push an output dataset, files included, to its remotes.

    `datalad push --to <remote>` in the dataset, for each of its declared
    remotes or the one given. This publishes data: check what the dataset
    holds and where the remote lives before running it. The project's own
    commits are not pushed.

    Examples
    --------
    ```bash
    inv push-output-dataset --name pilot02
    inv push-output-dataset --name pilot02 --remote elm
    ```
    """
    entry = _output_dataset_entry(c.config, name)
    targets = [r["name"] for r in entry["remotes"]]
    if not targets:
        raise ValueError(f"❌ Output dataset '{name}' declares no remote.")
    if remote:
        if remote not in targets:
            raise ValueError(f"❌ '{remote}' is not a remote of '{name}'.")
        targets = [remote]
    for target in targets:
        _datalad(["push", "--to", target], Path.cwd() / entry["path"])
        print(f"✅ Pushed {name} to {target}.")


@task(help={
    "name": "Name of the dataset, as declared under 'output_datasets' in invoke.yaml.",
    "content": "Also retrieve the files (default: the tree of names only).",
    "strict": "Raise instead of warning if retrieval fails.",
})
def get_output_dataset(c, name, content=False, strict=False):
    """📥 Restore an output dataset in a fresh clone of the project, from a remote.

    Installs the subdataset at the commit the project records, from the
    first of its remotes that answers (environment variables in the urls must
    be set as they were to create it); with `--content` also retrieves its
    files.

    Examples
    --------
    ```bash
    inv get-output-dataset --name pilot02 --content
    ```
    """
    entry = _output_dataset_entry(c.config, name)
    restore_output_dataset(Path.cwd(), entry, content=content, strict=strict)
