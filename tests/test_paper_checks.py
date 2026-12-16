"""Unit tests for airoh.paper_checks — the checks a paper hub adds to verify."""

import subprocess

import pytest

from airoh import binder
from airoh.paper import Component, fetch_component
from airoh.paper_checks import (
    check_binder,
    check_components,
    check_handbook_link,
    check_neurolibre,
    check_privacy,
)
from airoh.verify import FAIL, PASS, SKIP, WARN, Project
from tests.test_paper import make_remote, sh

TASKS = "from invoke import task\n@task\ndef fetch(c): pass\n@task\ndef run(c): pass\n" \
        "@task\ndef clean(c): pass\n"


@pytest.fixture
def hub(tmp_path):
    root = tmp_path / "hub"
    root.mkdir()
    sh("git", "init", "-q", cwd=root)
    for name in ("paper.md", "paper.bib", "myst.yml", "_toc.yml"):
        (root / name).write_text("")
    (root / "content").mkdir()
    (root / "content/figure.md").write_text("```{code-cell} python\nx = 1\n```\n"
                                            "Reads data/demo/output_data/table.csv.\n")
    return root


def config(url, commit, **extra):
    return {"data_dir": "data", "components": {"demo": {"url": url, "commit": commit}},
            **extra}


# --------------------------------------------------------------------------- #
# neurolibre
# --------------------------------------------------------------------------- #
def test_neurolibre_unfetched_component_only_warns(hub):
    finding = check_neurolibre(Project(config("https://x.org/demo.git", "abc"), hub))
    assert finding.status == WARN and "not fetched" in finding.details[0]


def test_neurolibre_fails_on_layout_and_url(hub):
    (hub / "_toc.yml").unlink()
    finding = check_neurolibre(Project(config("git@x.org:demo", "abc"), hub))
    assert finding.status == FAIL
    assert any("_toc.yml" in d for d in finding.details)
    assert any("https://" in d for d in finding.details)


def test_neurolibre_fails_on_missing_path_in_fetched_component(hub):
    (hub / "data/demo").mkdir(parents=True)
    finding = check_neurolibre(Project(config("https://x.org/demo.git", "abc"), hub))
    assert finding.status == FAIL and "does not exist" in finding.details[0]
    (hub / "data/demo/output_data").mkdir()
    (hub / "data/demo/output_data/table.csv").write_text("a\n")
    sh("git", "init", "-q", cwd=hub / "data/demo")
    finding = check_neurolibre(Project(config("https://x.org/demo.git", "abc"), hub))
    assert finding.status == WARN and "not committed" in finding.details[0]
    sh("git", "add", ".", cwd=hub / "data/demo")
    assert check_neurolibre(Project(config("https://x.org/demo.git", "abc"), hub)).status == PASS


# --------------------------------------------------------------------------- #
# components
# --------------------------------------------------------------------------- #
def test_components_at_pin_pass_and_drift_fails(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    settings = config(str(remote), shas[0])
    assert check_components(Project(settings, hub)).status == WARN  # not fetched
    fetch_component(hub, Component("demo", str(remote), shas[0], "data/demo"))
    finding = check_components(Project(settings, hub))
    assert finding.status == FAIL and "lacks fetch, run, clean" in finding.details[0]

    settings["components"]["demo"]["tasks"] = False
    assert check_components(Project(settings, hub)).status == PASS
    sh("git", "checkout", "-q", shas[1], cwd=hub / "data/demo")
    finding = check_components(Project(settings, hub))
    assert finding.status == FAIL and "invoke bump" in finding.details[0]


# --------------------------------------------------------------------------- #
# binder
# --------------------------------------------------------------------------- #
def test_binder_stale_then_fresh(hub, monkeypatch):
    monkeypatch.setattr(binder, "requirements_txt", lambda root: "pandas==2.0\n")
    (hub / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.11"\n')
    settings = config("https://x.org/demo.git", "abc")
    assert check_binder(Project(settings, hub)).status == FAIL
    binder.write_binder(hub, settings)
    assert check_binder(Project(settings, hub)).status == PASS
    settings["components"]["demo"]["commit"] = "def"
    assert check_binder(Project(settings, hub)).status == FAIL


# --------------------------------------------------------------------------- #
# handbook_link
# --------------------------------------------------------------------------- #
def test_handbook_link_checks_run_commits(tmp_path, hub):
    remote, shas = make_remote(tmp_path)
    fetch_component(hub, Component("demo", str(remote), shas[0], "data/demo"))
    runs = hub / "handbook/runs"
    runs.mkdir(parents=True)
    (hub / "handbook/index.md").write_text("**Last update:** 2999-01-01\n")
    entry = "| Status | Dates | Machine | Code |\n|---|---|---|---|\n" \
            "| Done | 2026-12-10 | elm | `demo` at `{commit}` |\n"
    (runs / "2026-12-10-a.md").write_text("# demo run\n" + entry.format(commit=shas[0][:7]))
    settings = config(str(remote), shas[0], handbook={"path": "handbook"})
    assert check_handbook_link(Project(settings, hub)).status == PASS
    (runs / "2026-12-10-a.md").write_text("# demo run\n" + entry.format(commit="deadbee"))
    assert check_handbook_link(Project(settings, hub)).status == FAIL


def test_handbook_link_requires_a_handbook(hub):
    assert check_handbook_link(Project(config("u", "c"), hub)).status == FAIL


# --------------------------------------------------------------------------- #
# privacy
# --------------------------------------------------------------------------- #
def test_privacy_finds_a_leaked_address_without_printing_it(hub):
    settings = {"review": {"path": "review"}}
    assert check_privacy(Project(settings, hub)).status == SKIP
    rounds = hub / "review/rounds/01-check"
    rounds.mkdir(parents=True)
    (rounds / "tracking.csv").write_text("name,email\nAda,ada@example.org\n")
    (hub / "review/feedback").mkdir()
    (hub / "review/feedback/feedback_log.csv").write_text(
        'id,quote\nR1-001,"This paragraph should cite the original dataset paper."\n')
    (hub / "paper.md").write_text("Contact ada@example.org.\n")
    subprocess.run(["git", "add", "paper.md"], cwd=hub, check=True)
    finding = check_privacy(Project(settings, hub))
    assert finding.status == FAIL
    assert "ada@example.org" not in " ".join(finding.details)
    assert "tracking.csv:2" in finding.details[0]

    settings["verify"] = {"privacy_allow": ["ada@example.org"]}
    assert check_privacy(Project(settings, hub)).status == PASS
    (hub / "paper.md").write_text("This paragraph should cite the original dataset paper.\n")
    finding = check_privacy(Project(settings, hub))
    assert finding.status == FAIL and "R1-001" in finding.details[0]


def test_neurolibre_warns_on_an_empty_registry(hub):
    (hub / "content/figure.md").write_text("```{code-cell} python\nx = 1\n```\n")
    finding = check_neurolibre(Project({"data_dir": "data"}, hub))
    assert finding.status == WARN and "repo2data cannot read" in finding.details[0]
