"""A force-stop during a save leaves a temp file that may hold personal answers:
the next save clears it, and git never picks it up."""
import os
import subprocess
import time
from pathlib import Path

import pytest

from src.json_store import replacing
from src.learned import LearnedAnswers
from src.profile_edit import update_answer

ROOT = Path(__file__).resolve().parents[2]


def leftover(folder, name, age):
    f = folder / name
    f.write_text("my answers")
    os.utime(f, (time.time() - age,) * 2)
    return f


def test_next_save_clears_only_its_own_old_leftovers(tmp_path):
    p = tmp_path / "learned_answers.json"
    old = leftover(tmp_path, "learned_answers.json.abcd1234.tmp", 3600)
    fresh = leftover(tmp_path, "learned_answers.json.efgh5678.tmp", 0)      # maybe still being written
    others = [leftover(tmp_path, n, 3600) for n in
              ("notes.tmp", "other.json.abcd1234.tmp", "learned_answers.json.bak", "learned_answers.json.my.copy.tmp")]
    assert LearnedAnswers(p).save("Favourite editor?", "vim")
    assert not old.exists() and fresh.exists() and all(f.exists() for f in others)


def test_a_leftover_that_cannot_be_removed_does_not_stop_the_save(tmp_path, monkeypatch):
    p = tmp_path / "a.txt"
    old = leftover(tmp_path, "a.txt.abcd1234.tmp", 3600)
    real = Path.unlink

    def unlink(self, *a, **k):
        if self == old:
            raise PermissionError("locked")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "unlink", unlink)
    with replacing(p) as tmp:
        tmp.write_text("new")
    assert p.read_text() == "new"


def test_profile_edit_clears_leftovers_too(tmp_path):
    p = tmp_path / "profile.yaml"
    p.write_text("# mine\ncommon_answers:\n  degree: BSc\n")
    p.chmod(0o640)
    old = leftover(tmp_path, "profile.yaml.abcd1234.tmp", 3600)
    update_answer(p, {"common_answers": {"degree": "BSc"}}, "profile:degree", "MSc")
    assert p.read_text() == '# mine\ncommon_answers:\n  degree: "MSc"\n'
    assert not old.exists() and p.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("name", ["config/learned_answers.json.x1.tmp", "config/answer_bank.yaml.x1.tmp",
                                  "config/profile.yaml.x1.tmp", "applications.xlsx.x1.tmp"])
def test_git_ignores_temp_files(name):
    assert subprocess.run(["git", "check-ignore", "-q", name], cwd=ROOT).returncode == 0
