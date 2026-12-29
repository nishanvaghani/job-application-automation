"""Findings 22 and 23: the demo can never submit, and never deletes your files."""
import pytest
import yaml

from scripts import demo_sandbox
from src.apply import applier_for
from src.config import Config
from src.discover import Job

JOB = Job(company="acme", job_id="1", title="Engineer", location="", url="u")


@pytest.mark.parametrize("override", [None, True, False])
@pytest.mark.parametrize("env", [None, "true"])
def test_never_submit_beats_every_other_switch(cfg, llm, monkeypatch, override, env):
    cfg.settings["never_submit"] = True
    if env:
        monkeypatch.setenv("AUTO_SUBMIT", env)
    assert cfg.auto_submit is False
    assert applier_for(JOB, cfg, llm, submit_override=override)._auto_submit() is False


def test_without_it_the_submit_choice_still_works(cfg, llm):
    assert applier_for(JOB, cfg, llm, submit_override=True)._auto_submit() is True
    assert applier_for(JOB, cfg, llm, submit_override=False)._auto_submit() is False
    assert applier_for(JOB, cfg, llm)._auto_submit() is True


def test_the_built_demo_can_not_submit(tmp_path, monkeypatch):
    dest = tmp_path / "demo"
    demo_sandbox.build(dest)
    settings = yaml.safe_load((dest / "config" / "settings.yaml").read_text())
    monkeypatch.setenv("AUTO_SUBMIT", "true")
    c = Config(settings=settings, profile={}, boards=[], puter_token="", puter_base_url="", root=dest)
    assert settings["never_submit"] is True and c.auto_submit is False


def test_rebuilding_over_an_old_demo_works(tmp_path):
    dest = tmp_path / "demo"
    demo_sandbox.build(dest)
    (dest / "old.txt").write_text("x")
    demo_sandbox.build(dest)
    assert not (dest / "old.txt").exists()


def test_an_existing_empty_folder_is_fine(tmp_path):
    demo_sandbox.build(tmp_path)
    assert (tmp_path / "src").is_dir()


def test_a_folder_with_your_files_is_refused(tmp_path):
    (tmp_path / "thesis.txt").write_text("years of work")
    with pytest.raises(SystemExit):
        demo_sandbox.build(tmp_path)
    assert (tmp_path / "thesis.txt").read_text() == "years of work"


def test_a_file_or_a_link_is_refused(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    real = tmp_path / "real"
    demo_sandbox.build(real)
    link = tmp_path / "link"
    link.symlink_to(real)
    for p in (f, link):
        with pytest.raises(SystemExit):
            demo_sandbox.build(p)
    assert f.read_text() == "x" and (real / "src").is_dir()


@pytest.mark.parametrize("where", ["repo", "parent", "inside"])
def test_the_project_itself_is_refused(tmp_path, monkeypatch, where):
    # A stand-in project: the check must hold even if a marker file is there.
    repo = tmp_path / "home" / "project"
    (repo / "src").mkdir(parents=True)
    monkeypatch.setattr(demo_sandbox, "ROOT", repo)
    dest = {"repo": repo, "parent": repo.parent, "inside": repo / "src"}[where]
    (dest / ".autojob-demo-sandbox").write_text("")
    with pytest.raises(SystemExit):
        demo_sandbox.build(dest)
    assert (repo / "src").is_dir()
