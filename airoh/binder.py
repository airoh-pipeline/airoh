# src/airoh/binder.py
"""📦 Generate the ``binder/`` folder NeuroLibre reads, from the hub's own records.

NeuroLibre builds a preprint from three files under ``binder/``:

- ``runtime.txt`` — the Python version, from ``requires-python`` in pyproject.toml;
- ``requirements.txt`` — what the executable pages import, from ``uv export``
  of the locked environment, without the ``dev`` group (airoh, invoke and
  jupyter-book run the hub's tasks; the pages never import them);
- ``data_requirement.json`` — one repo2data entry per component, so NeuroLibre
  installs each one under ``data/<name>``, exactly where ``invoke fetch`` puts it.

All three are generated, never edited by hand: ``invoke run-binder`` writes
them, and the hub's ``verify`` fails when they differ from what would be
generated now.

repo2data cannot check out a pinned commit today: it installs the default
branch. Each entry still carries ``commit``, the key a proposed upstream change
honours. Today's repo2data ignores it, and a changed entry on an existing
install does not re-install: ``datalad install`` either refuses the non-empty
folder or does nothing while the cache record claims the new entry (tested
2026-12-16 on repo2data b47b92c). Until the change lands, the pin is enforced
locally (``invoke fetch``) and attested by ``invoke status`` and the
article's provenance page, which shows the commit actually installed.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

from airoh.paper import load_components

BINDER_FILES = ("runtime.txt", "requirements.txt", "data_requirement.json")


def runtime_txt(root):
    """``python-X.Y`` from the lower bound of ``requires-python``."""
    text = (Path(root) / "pyproject.toml").read_text()
    match = re.search(r'requires-python\s*=\s*"[^"\d]*(\d+\.\d+)', text)
    if not match:
        raise ValueError("pyproject.toml has no `requires-python = \">=X.Y\"`")
    return f"python-{match.group(1)}\n"


def requirements_txt(root):
    """The locked dependencies of the pages, as ``uv export`` writes them."""
    if shutil.which("uv") is None:
        raise RuntimeError("uv is required to export binder/requirements.txt")
    result = subprocess.run(
        ["uv", "export", "--frozen", "--no-dev", "--no-hashes", "--no-header",
         "--no-emit-project", "--format", "requirements-txt"],
        cwd=str(root), capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        raise RuntimeError(f"uv export failed:\n{result.stderr.strip()}")
    return result.stdout


def data_requirement(config):
    """repo2data entries for every component (never the handbook or review)."""
    entries = {}
    for component in load_components(config):
        entries[component.name] = {
            "src": component.url,
            "dst": "../data",
            "projectName": component.name,
            "dataLayout": "neurolibre",
            "commit": component.commit,
        }
    return entries


def binder_contents(root, config):
    """The three ``binder/`` files as they should be: ``{filename: text}``."""
    return {
        "runtime.txt": runtime_txt(root),
        "requirements.txt": requirements_txt(root),
        "data_requirement.json": json.dumps(data_requirement(config), indent=2) + "\n",
    }


def write_binder(root, config):
    """Write the ``binder/`` files; return the names that changed."""
    binder = Path(root) / "binder"
    binder.mkdir(exist_ok=True)
    changed = []
    for name, text in binder_contents(root, config).items():
        path = binder / name
        if not path.is_file() or path.read_text() != text:
            path.write_text(text)
            changed.append(name)
    print(f"📦 binder/: {', '.join(changed) + ' updated' if changed else 'up to date'}")
    return changed


def stale_binder_files(root, config):
    """Names of ``binder/`` files that differ from what would be generated now."""
    binder = Path(root) / "binder"
    return [name for name, text in binder_contents(root, config).items()
            if not (binder / name).is_file() or (binder / name).read_text() != text]
