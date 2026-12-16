"""Unit tests for airoh.paper and airoh.binder, on throwaway git repositories."""

import json
import subprocess
import sys

import pytest
from invoke import Exit

from airoh.binder import data_requirement, runtime_txt
from airoh.paper import (
    Component,
    bump_component,
    component_status,
    fetch_component,
    format_status,
    invoke_component,
    load_companion,
    load_components,
    remove_clone,
    resolve_url,
    select_components,
)


def sh(*args, cwd):
    return subprocess.run(args, cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout.strip()


def make_remote(tmp_path, name="demo", n_commits=2):
    """A bare 'remote' with ``n_commits`` commits, and the list of their shas."""
    work = tmp_path / f"{name}-work"
    work.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=work)
    sh("git", "config", "user.email", "t@example.org", cwd=work)
    sh("git", "config", "user.name", "T", cwd=work)
    shas = []
    for index in range(n_commits):
        (work / "file.txt").write_text(f"{index}\n")
        sh("git", "add", ".", cwd=work)
        sh("git", "commit", "-q", "-m", f"c{index}", cwd=work)
        shas.append(sh("git", "rev-parse", "HEAD", cwd=work))
    bare = tmp_path / f"{name}.git"
    sh("git", "clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    return bare, shas


@pytest.fixture
def hub(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    sh("git", "init", "-q", cwd=root)
    return root


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
CONFIG = {
    "data_dir": "data",
    "components": {
        "demo": {"url": "https://example.org/demo.git", "commit": "abc1234"},
        "raw": {"url": "https://example.org/raw.git", "commit": "def5678",
                "tasks": False},
    },
    "handbook": {"url": "../s.handbook.git", "commit": "123abcd", "path": "handbook"},
}


def test_load_components_keeps_order_and_defaults():
    components = load_components(CONFIG)
    assert [c.name for c in components] == ["demo", "raw"]
    assert components[0].path == "data/demo"
    assert components[0].tasks and not components[1].tasks


def test_load_companion_is_never_invoked():
    handbook = load_companion(CONFIG, "handbook")
    assert handbook.path == "handbook" and handbook.tasks is False
    assert load_companion(CONFIG, "review") is None


def test_select_components():
    components = load_components(CONFIG)
    assert select_components(components, None) == []
    assert [c.name for c in select_components(components, "all")] == ["demo", "raw"]
    assert [c.name for c in select_components(components, "raw, demo")] == ["raw", "demo"]


def test_select_unknown_component_lists_valid_names():
    with pytest.raises(Exit) as error:
        select_components(load_components(CONFIG), "nope")
    assert "demo, raw" in str(error.value.message)


@pytest.mark.parametrize("origin, url, expected", [
    ("git@github.com:org/s.paper.git", "../s.handbook.git", "git@github.com:org/s.handbook.git"),
    ("https://github.com/org/s.paper.git", "../s.handbook.git",
     "https://github.com/org/s.handbook.git"),
    ("git@github.com:org/s.paper.git", "../../other/x.git", "git@github.com:other/x.git"),
])
def test_resolve_url_against_origin(hub, origin, url, expected):
    sh("git", "remote", "add", "origin", origin, cwd=hub)
    assert resolve_url(hub, url) == expected


def test_resolve_url_against_a_local_origin_falls_back_to_a_working_clone(tmp_path, hub):
    (tmp_path / "s.handbook").mkdir()
    sh("git", "remote", "add", "origin", str(tmp_path / "s.paper"), cwd=hub)
    assert resolve_url(hub, "../s.handbook.git") == str(tmp_path / "s.handbook")


def test_resolve_url_without_origin_is_a_path(hub):
    assert resolve_url(hub, "../x.git") == str((hub.parent / "x.git").resolve())
    assert resolve_url(hub, "https://a/b.git") == "https://a/b.git"


# --------------------------------------------------------------------------- #
# Fetch, status, bump, clean
# --------------------------------------------------------------------------- #
def test_fetch_clones_at_pin_and_is_idempotent(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    component = Component("demo", str(remote), shas[0], "data/demo")
    assert fetch_component(hub, component)
    assert sh("git", "rev-parse", "HEAD", cwd=hub / "data/demo") == shas[0]
    (hub / "data/demo/file.txt").write_text("local work\n")
    fetch_component(hub, component)  # no-op: never resets work
    assert (hub / "data/demo/file.txt").read_text() == "local work\n"


def test_fetch_symlinks_a_source(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    component = Component("demo", str(remote), shas[0], "data/demo")
    fetch_component(hub, component, source=str(tmp_path / "demo-work"))
    assert (hub / "data/demo").is_symlink()


def test_fetch_tolerant_of_missing_access(tmp_path, hub, capsys):
    component = Component("review", str(tmp_path / "missing.git"), None, "review")
    assert fetch_component(hub, component, strict=False) is False
    assert not (hub / "review").exists()
    assert "skipping" in capsys.readouterr().out
    with pytest.raises(Exit):
        fetch_component(hub, component, strict=True)


def test_status_and_bump(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    (hub / "invoke.yaml").write_text(
        f"components:\n  demo: {{url: {remote}, commit: {shas[0]}}}  # keep me\n")
    component = Component("demo", str(remote), shas[0], "data/demo")
    fetch_component(hub, component)

    status = component_status(hub, component)
    assert status["at_pin"] and not status["dirty"] and status["pushed"]
    assert "at pin, clean" in format_status(status)

    sh("git", "checkout", "-q", shas[1], cwd=hub / "data/demo")
    assert not component_status(hub, component)["at_pin"]
    assert bump_component(hub, hub / "invoke.yaml", component) == shas[1]
    text = (hub / "invoke.yaml").read_text()
    assert shas[1] in text and shas[0] not in text and "# keep me" in text


def test_bump_refuses_unpushed_head(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    (hub / "invoke.yaml").write_text(f"components:\n  demo: {{commit: {shas[0]}}}\n")
    component = Component("demo", str(remote), shas[0], "data/demo")
    fetch_component(hub, component)
    clone = hub / "data/demo"
    sh("git", "-c", "user.email=t@e", "-c", "user.name=T", "commit", "-q",
       "--allow-empty", "-m", "local", cwd=clone)
    with pytest.raises(Exit, match="push it first"):
        bump_component(hub, hub / "invoke.yaml", component)


def test_status_ignores_repo2data_cache_record(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    component = Component("demo", str(remote), shas[-1], "data/demo")
    fetch_component(hub, component)
    (hub / "data/demo/demo_repo2data_cache_record.json").write_text("{}")
    assert component_status(hub, component)["dirty"] is False


def test_remove_clone_refuses_unsaved_work(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    component = Component("demo", str(remote), shas[-1], "data/demo")
    fetch_component(hub, component)
    (hub / "data/demo/new.txt").write_text("unsaved")
    with pytest.raises(Exit, match="Refusing"):
        remove_clone(hub, component)
    (hub / "data/demo/new.txt").unlink()
    remove_clone(hub, component)
    assert not (hub / "data/demo").exists()


# --------------------------------------------------------------------------- #
# Invoking a component
# --------------------------------------------------------------------------- #
def test_invoke_component_runs_in_its_folder_without_virtualenv(tmp_path, hub, monkeypatch):
    (hub / "data/demo").mkdir(parents=True)
    script = tmp_path / "fake_invoke.py"
    script.write_text("import os, sys, pathlib\n"
                      "pathlib.Path('called.txt').write_text("
                      "' '.join(sys.argv[1:]) + '|' + os.environ.get('VIRTUAL_ENV', ''))\n")
    monkeypatch.setenv("VIRTUAL_ENV", "/hub/.venv")
    component = Component("demo", None, None, "data/demo")
    invoke_component(hub, component, ["run", "--force"], runner=f"{sys.executable} {script}")
    assert (hub / "data/demo/called.txt").read_text() == "run --force|"


def test_invoke_component_failure_exits(tmp_path, hub):
    (hub / "data/demo").mkdir(parents=True)
    component = Component("demo", None, None, "data/demo")
    with pytest.raises(Exit):
        invoke_component(hub, component, ["run"], runner=f"{sys.executable} -c 'exit(3)'")


def test_invoke_component_skips_data_repositories(hub, capsys):
    invoke_component(hub, Component("raw", None, None, "data/raw", tasks=False), ["run"])
    assert "no tasks" in capsys.readouterr().out


def test_invoke_unfetched_component_points_at_fetch(hub):
    with pytest.raises(Exit, match="invoke fetch"):
        invoke_component(hub, Component("demo", None, None, "data/demo"), ["run"])


# --------------------------------------------------------------------------- #
# Binder
# --------------------------------------------------------------------------- #
def test_runtime_txt_from_requires_python(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.11"\n')
    assert runtime_txt(tmp_path) == "python-3.11\n"


def test_data_requirement_has_one_entry_per_component():
    entries = data_requirement(CONFIG)
    assert list(entries) == ["demo", "raw"]
    assert entries["demo"] == {"src": "https://example.org/demo.git", "dst": "../data",
                               "projectName": "demo", "dataLayout": "neurolibre",
                               "commit": "abc1234"}
    json.dumps(entries)
