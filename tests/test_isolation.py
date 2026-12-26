"""The suite refuses a chezmoi or git with the real HOME or git settings (spec §11).

The programs started here don't exist, so if the check broke, nothing would run.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
from pathlib import Path

import pytest

from cheztui.runner import run_subprocess
from tests.conftest import Scratch
from tests.isolation import Isolation, NotIsolated, problem

PROGRAMS = ("chezmoi", "git", "python3")


@pytest.mark.parametrize("program", PROGRAMS)
async def test_undoing_the_fixtures_environment_is_refused(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch, isolation: Isolation, program: str
):
    argv = [str(scratch.root / "missing" / program), "status"]
    with pytest.raises(FileNotFoundError):  # let through: only the program is missing
        await run_subprocess(argv)

    monkeypatch.undo()  # the mistake: it drops the scratch HOME and git config too

    with pytest.raises(NotIsolated, match="HOME is"):
        subprocess.run(argv, check=False)
    with pytest.raises(NotIsolated, match="HOME is"):
        await run_subprocess(argv, env={"EDITOR": "x"})
    assert len(isolation.refused) == 2
    isolation.refused.clear()


def test_a_refusal_the_code_caught_still_fails_the_test(tmp_path: Path, isolation: Isolation):
    with contextlib.suppress(Exception):
        subprocess.run([str(tmp_path / "missing" / "git")], env={}, check=False)
    with pytest.raises(NotIsolated, match="refused to start"):
        isolation.verify()  # as the autouse fixture does when a test ends


@pytest.mark.parametrize("program", PROGRAMS)
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HOME", "/real"),
        ("HOME", None),
        ("XDG_CONFIG_HOME", "/real/.config"),
        ("GIT_CONFIG_GLOBAL", "/real/.gitconfig"),
        ("GIT_CONFIG_NOSYSTEM", None),
    ],
)
def test_each_setting_is_checked(scratch: Scratch, program: str, name: str, value: str | None):
    env = dict(os.environ)
    assert problem([program], env, scratch.root) is None
    del env[name]
    if value is not None:
        env[name] = value
    why = problem([program], env, scratch.root)
    assert why is not None
    assert why.startswith(name)


def test_chezmois_own_dirs_are_checked(scratch: Scratch):
    env = {**os.environ, "XDG_DATA_HOME": "/real/.local/share"}
    assert problem(["chezmoi"], env, scratch.root) == "XDG_DATA_HOME is '/real/.local/share'"
    assert problem(["git"], env, scratch.root) is None


def test_other_programs_may_use_the_real_environment(tmp_path: Path):
    assert problem(["sh", "-c", "exit"], {"HOME": "/real"}, tmp_path) is None
    assert problem(["uv", "export"], {"HOME": "/real"}, tmp_path) is None
