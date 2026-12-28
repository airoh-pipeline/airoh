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
    output_dataset_path,
    output_dataset_status,
    push_output_dataset,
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
    return Context(config=Config(overrides={"output_datasets": config}))


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A plain git project, and the config of one output dataset with a sibling on disk."""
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


def plain(tmp_path):
    return {"exp": {"path": "output_data/exp",
                    "sibling": {"name": "store", "url": str(tmp_path / "sibling")}}}


def ria(tmp_path):
    return {"exp": {"path": "output_data/exp",
                    "sibling": {"name": "store", "url": f"ria+file://{tmp_path / 'ria'}"}}}


# ---- the entry ---------------------------------------------------------------

def test_entry_unknown_name_raises():
    with pytest.raises(ValueError, match="not found in invoke.yaml"):
        _output_dataset_entry({}, "missing")


def test_entry_requires_path():
    with pytest.raises(ValueError, match="must define 'path'"):
        _output_dataset_entry({"output_datasets": {"exp": {"sibling": {}}}}, "exp")


def test_entry_sibling_needs_name_and_url():
    config = {"output_datasets": {"exp": {"path": "o/exp", "sibling": {"name": "elm"}}}}
    with pytest.raises(ValueError, match="'name' and 'url'"):
        _output_dataset_entry(config, "exp")


def test_entry_accepts_plain_path():
    entry = _output_dataset_entry({"output_datasets": {"exp": "o/exp"}}, "exp")
    assert entry == {"path": "o/exp", "cfg_proc": None, "sibling": None, "url": None}


def test_output_dataset_path():
    assert str(output_dataset_path(context({"exp": "o/exp"}), "exp")) == "o/exp"


# ---- the life of a dataset ----------------------------------------------------

@needs_datalad
@pytest.mark.parametrize("config", [plain, ria])
def test_create_save_push_restore(project, tmp_path, monkeypatch, config):
    declared = config(tmp_path)
    c = context(declared)
    entry = _output_dataset_entry(c.config, "exp")
    dataset = project / "output_data" / "exp"

    create_output_dataset(c, "exp")
    assert (dataset / ".datalad").is_dir()
    assert "store" in git(["remote"], dataset).split()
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

    assert output_dataset_status(project, entry) == [
        f"{git(['rev-parse', '--short=7', 'HEAD'], dataset)} of output_data/exp is not on "
        "'store': run push-output-dataset"]
    finding = check_output_datasets(Project({"output_datasets": declared}, project))
    assert finding.status == WARN

    push_output_dataset(c, "exp")
    assert output_dataset_status(project, entry) == []
    finding = check_output_datasets(Project({"output_datasets": declared}, project))
    assert finding.status == PASS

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
    assert check_output_datasets(
        Project({"output_datasets": declared}, clone)).status == SKIP
    monkeypatch.chdir(clone)
    get_output_dataset(c, "exp", content=True, strict=True)
    restored = clone / "output_data" / "exp"
    assert (restored / "clip.bk2").read_bytes() == bytes(range(256)) * 8
    assert git(["rev-parse", "HEAD"], restored) == git(["rev-parse", "HEAD"], dataset)


@needs_datalad
def test_save_before_create_raises(project):
    with pytest.raises(RuntimeError, match="create-output-dataset first"):
        save_output_dataset(context({"exp": "output_data/exp"}), "exp")


@needs_datalad
def test_dataset_without_sibling(project):
    c = context({"exp": {"path": "output_data/exp", "cfg_proc": "text2git"}})
    create_output_dataset(c, "exp")
    (project / "output_data" / "exp" / "table.csv").write_text("a,b\n1,2\n")
    save_output_dataset(c, "exp")
    assert output_dataset_status(project, _output_dataset_entry(c.config, "exp")) == []
    with pytest.raises(ValueError, match="declares no sibling"):
        push_output_dataset(c, "exp")


def test_check_skips_when_nothing_declared(tmp_path):
    assert check_output_datasets(Project({}, tmp_path)).status == SKIP
