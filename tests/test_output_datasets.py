"""Output datasets, on real datalad datasets in a temporary folder (no network)."""

import shutil
import subprocess

import pytest
from invoke import Context
from invoke.config import Config

import airoh.datalad as datalad_module
from airoh.datalad import (
    _output_dataset_entry,
    create_output_dataset,
    get_output_dataset,
    make_output_dataset,
    output_dataset_path,
    output_dataset_status,
    push_output_dataset,
    resolve_url,
    save_output_dataset,
)
from airoh.verify import PASS, SKIP, WARN, Project, check_output_datasets

needs_datalad = pytest.mark.skipif(
    not (shutil.which("datalad") and shutil.which("git-annex")),
    reason="needs the datalad and git-annex commands")


def git(args, cwd):
    return subprocess.run(["git"] + args, cwd=str(cwd), capture_output=True, text=True,
                          check=True).stdout.strip()


def context(config):
    return Context(config=Config(overrides=config))


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A plain git project, the current directory of the test."""
    for key, value in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@example.org"),
                       ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@example.org")):
        monkeypatch.setenv(key, value)
        monkeypatch.setitem(datalad_module._NONINTERACTIVE_ENV, key, value)
    root = tmp_path / "project"
    root.mkdir()
    git(["init", "-q", "-b", "main"], root)
    (root / "README.md").write_text("project\n")
    git(["add", "."], root)
    git(["commit", "-qm", "init"], root)
    monkeypatch.chdir(root)
    return root


def declare(**remotes):
    """One output dataset `exp` that uses every remote given, as `name=url`."""
    return {"remotes": {name: {"url": url} for name, url in remotes.items()},
            "output_datasets": {"exp": {"path": "output_data/exp",
                                        "remotes": list(remotes)}}}


def plain(tmp_path, monkeypatch):
    return declare(store=str(tmp_path / "siblings" / "{name}"))


def ria(tmp_path, monkeypatch):
    return declare(store=f"ria+file://{tmp_path / 'ria'}")


def from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AIROH_TEST_STORE", str(tmp_path / "private"))
    return declare(store="${AIROH_TEST_STORE}/{name}")


def ria_from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("AIROH_TEST_STORE", str(tmp_path / "private"))
    return declare(store="ria+file://${AIROH_TEST_STORE}")


def two_remotes(tmp_path, monkeypatch):
    monkeypatch.setenv("AIROH_TEST_STORE", str(tmp_path / "private"))
    return declare(store="${AIROH_TEST_STORE}/{name}",
                   archive=f"ria+file://{tmp_path / 'ria'}")


# ---- the entry ---------------------------------------------------------------

def test_entry_unknown_name_raises():
    with pytest.raises(ValueError, match="not found in invoke.yaml"):
        _output_dataset_entry({}, "missing")


def test_entry_requires_path():
    with pytest.raises(ValueError, match="must define 'path'"):
        _output_dataset_entry({"output_datasets": {"exp": {"sibling": {}}}}, "exp")


def test_entry_remote_must_be_declared():
    config = {"output_datasets": {"exp": {"path": "o/exp", "remotes": ["elm"]}}}
    with pytest.raises(ValueError, match="must be declared under 'remotes'"):
        _output_dataset_entry(config, "exp")


def test_entry_accepts_plain_path():
    entry = _output_dataset_entry({"output_datasets": {"exp": "o/exp"}}, "exp")
    assert entry == {"name": "exp", "path": "o/exp", "cfg_proc": None, "remotes": []}


def test_entry_puts_the_dataset_name_in_the_url_and_leaves_variables():
    entry = _output_dataset_entry(declare(elm="${STORE}/{name}"), "exp")
    assert entry["remotes"] == [{"name": "elm", "url": "${STORE}/exp"}]


def test_resolve_url_reads_the_environment():
    remote = {"name": "elm", "url": "ssh://${HOST}${ROOT}/exp"}
    assert resolve_url(remote, {"HOST": "h", "ROOT": "/data"}) == "ssh://h/data/exp"


def test_resolve_url_names_the_missing_variables():
    remote = {"name": "elm", "url": "ssh://${HOST}${ROOT}/exp"}
    with pytest.raises(ValueError, match="'elm' needs the environment variable.* ROOT"):
        resolve_url(remote, {"HOST": "h"})


def test_output_dataset_path():
    c = context({"output_datasets": {"exp": "o/exp"}})
    assert str(output_dataset_path(c, "exp")) == "o/exp"


# ---- the life of a dataset ----------------------------------------------------

@needs_datalad
@pytest.mark.parametrize(
    "config", [plain, ria, from_environment, ria_from_environment, two_remotes])
def test_create_save_push_restore(project, tmp_path, monkeypatch, config):
    declared = config(tmp_path, monkeypatch)
    names = declared["output_datasets"]["exp"]["remotes"]
    c = context(declared)
    entry = _output_dataset_entry(c.config, "exp")
    dataset = project / "output_data" / "exp"

    create_output_dataset(c, "exp")
    assert (dataset / ".datalad").is_dir()
    assert set(names) <= set(git(["remote"], dataset).split())
    # an address read from the environment is never written in the project
    private = str(tmp_path / "private")
    assert private not in (project / ".gitmodules").read_text()
    assert private not in git(["log", "-p", "--all"], project)
    assert git(["status", "--porcelain"], project) == ""          # registration committed
    commits = git(["rev-list", "--count", "HEAD"], project)
    create_output_dataset(c, "exp")                                # repeatable
    assert git(["rev-list", "--count", "HEAD"], project) == commits

    # created, never pushed
    assert any("is not on 'store'" in p for p in output_dataset_status(project, entry))

    (dataset / "clip.bk2").write_bytes(bytes(range(256)) * 8)
    assert any("unsaved" in p for p in output_dataset_status(project, entry))

    (project / "other.txt").write_text("unrelated\n")
    git(["add", "other.txt"], project)                             # staged, must stay staged
    save_output_dataset(c, "exp", message="One clip")
    assert git(["ls-tree", "HEAD", "output_data/exp"], project).split()[2] == git(
        ["rev-parse", "HEAD"], dataset)
    assert git(["status", "--porcelain"], project) == "A  other.txt"

    short = git(["rev-parse", "--short=7", "HEAD"], dataset)
    assert output_dataset_status(project, entry) == [
        f"{short} of output_data/exp is not on '{name}': run push-output-dataset"
        for name in names]
    assert check_output_datasets(Project(declared, project)).status == WARN

    push_output_dataset(c, "exp", remote=names[0])
    assert len(output_dataset_status(project, entry)) == len(names) - 1
    push_output_dataset(c, "exp")
    assert output_dataset_status(project, entry) == []
    # the verify check needs no environment variable
    monkeypatch.setattr(datalad_module, "resolve_url", None)
    assert check_output_datasets(Project(declared, project)).status == PASS
    monkeypatch.undo()
    monkeypatch.chdir(project)
    declared = config(tmp_path, monkeypatch)

    # a commit in the dataset that the project does not record
    (dataset / "clip2.bk2").write_bytes(b"x" * 100)
    subprocess.run(["datalad", "save", "-m", "more"], cwd=dataset, check=True,
                   capture_output=True)
    assert any("the project records" in p for p in output_dataset_status(project, entry))
    save_output_dataset(c, "exp", message="Second clip")
    push_output_dataset(c, "exp")
    git(["commit", "-qm", "other"], project)

    # a fresh clone of the project gets the dataset back from the sibling
    clone = tmp_path / "clone"
    git(["clone", "-q", str(project), str(clone)], tmp_path)
    assert check_output_datasets(Project(declared, clone)).status == SKIP
    monkeypatch.chdir(clone)
    get_output_dataset(c, "exp", content=True, strict=True)
    restored = clone / "output_data" / "exp"
    assert (restored / "clip.bk2").read_bytes() == bytes(range(256)) * 8
    assert git(["rev-parse", "HEAD"], restored) == git(["rev-parse", "HEAD"], dataset)
    # the clone has the declared remotes and nothing left to save or push
    assert output_dataset_status(clone, entry) == []


@needs_datalad
def test_save_before_create_raises(project):
    with pytest.raises(RuntimeError, match="create-output-dataset first"):
        save_output_dataset(context({"output_datasets": {"exp": "output_data/exp"}}), "exp")


@needs_datalad
def test_save_only_the_given_paths(project):
    c = context({"output_datasets": {"exp": "output_data/exp"}})
    create_output_dataset(c, "exp")
    dataset = project / "output_data" / "exp"
    for subject in ("sub-01", "sub-03"):
        (dataset / subject).mkdir()
        (dataset / subject / "clip.bk2").write_text(subject)
    save_output_dataset(c, "exp", message="Clips of sub-01", path=["sub-01"])
    tracked = git(["ls-tree", "-r", "--name-only", "HEAD"], dataset).splitlines()
    assert "sub-01/clip.bk2" in tracked and "sub-03/clip.bk2" not in tracked
    assert git(["status", "--porcelain"], dataset) == "?? sub-03/"
    assert git(["ls-tree", "HEAD", "output_data/exp"], project).split()[2] == git(
        ["rev-parse", "HEAD"], dataset)
    save_output_dataset(c, "exp", message="The rest", path=[])  # what the command line gives
    assert git(["status", "--porcelain"], dataset) == ""


@needs_datalad
def test_dataset_without_remote(project):
    c = context({"output_datasets": {"exp": {"path": "output_data/exp",
                                             "cfg_proc": "text2git"}}})
    create_output_dataset(c, "exp")
    (project / "output_data" / "exp" / "table.csv").write_text("a,b\n1,2\n")
    save_output_dataset(c, "exp")
    assert output_dataset_status(project, _output_dataset_entry(c.config, "exp")) == []
    with pytest.raises(ValueError, match="declares no remote"):
        push_output_dataset(c, "exp")


def test_check_skips_when_nothing_declared(tmp_path):
    assert check_output_datasets(Project({}, tmp_path)).status == SKIP


@needs_datalad
def test_missing_variable_stops_before_anything_is_created(project, monkeypatch):
    monkeypatch.delenv("AIROH_TEST_STORE", raising=False)
    config = declare(store="${AIROH_TEST_STORE}/{name}")
    with pytest.raises(ValueError, match="AIROH_TEST_STORE"):
        make_output_dataset(project, _output_dataset_entry(config, "exp"))
    assert not (project / "output_data").exists()


@needs_datalad
def test_restore_without_the_variable_skips_the_remote(
        project, tmp_path, monkeypatch, capsys):
    c = context(from_environment(tmp_path, monkeypatch))
    create_output_dataset(c, "exp")
    save_output_dataset(c, "exp")
    push_output_dataset(c, "exp")
    # Cloned through a bare copy, as from a forge: the `./output_data/exp` that
    # .gitmodules holds resolves to nothing there.
    git(["clone", "-q", "--bare", str(project), str(tmp_path / "forge.git")], tmp_path)
    clone = tmp_path / "clone"
    git(["clone", "-q", str(tmp_path / "forge.git"), str(clone)], tmp_path)
    monkeypatch.chdir(clone)
    monkeypatch.delenv("AIROH_TEST_STORE")
    get_output_dataset(c, "exp")
    assert "needs the environment variable(s) AIROH_TEST_STORE" in capsys.readouterr().out
    assert not (clone / "output_data" / "exp" / ".git").exists()
    with pytest.raises(RuntimeError, match="could not be installed"):
        get_output_dataset(c, "exp", strict=True)
