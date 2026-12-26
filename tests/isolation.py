"""Refuses a chezmoi or git start that would use the machine's own home or git
settings (spec §11).

The `scratch` fixture's environment can be lost mid-test: `monkeypatch.undo()`
drops it along with the test's own patches. So this checks the environment each
process is really given, in an audit hook, which no `monkeypatch` can undo.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

_CONFIG_DIRS = ("XDG_CONFIG_HOME",)
# chezmoi's default source, cache and state are in these.
_ALL_DIRS = (*_CONFIG_DIRS, "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")


class NotIsolated(AssertionError):
    """A test was about to run chezmoi or git outside its scratch setup."""


def problem(argv: Sequence[str], env: Mapping[str, str], root: Path) -> str | None:
    """Why `argv` must not start with `env`, when everything scratch is under `root`.

    Only chezmoi, git and Python are checked, by name: a Python that a test
    starts runs cheztui, whose own chezmoi and git calls this process can't see.
    """
    program = Path(argv[0]).name
    if program == "git":
        dirs = _CONFIG_DIRS
    elif program in ("chezmoi", "cheztui") or program.startswith("python"):
        dirs = _ALL_DIRS
    else:
        return None

    def scratch(path: str) -> bool:
        return Path(path).resolve().is_relative_to(root.resolve())

    home = env.get("HOME")
    if not home or not scratch(home):
        return f"HOME is {home!r}"
    for name in dirs:
        # Unset or empty, it falls back to a dir under HOME.
        if (path := env.get(name)) and not scratch(path):
            return f"{name} is {path!r}"
    git_config = env.get("GIT_CONFIG_GLOBAL")
    if git_config and git_config != os.devnull and not scratch(git_config):
        return f"GIT_CONFIG_GLOBAL is {git_config!r}"
    if env.get("GIT_CONFIG_NOSYSTEM") != "1":
        return "GIT_CONFIG_NOSYSTEM isn't 1"
    return None


class Isolation:
    """The check on every process this one starts, from `install` until `end`."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._on = True
        # Kept as well as raised: the code under test may catch the exception.
        self.refused: list[str] = []

    def install(self) -> None:
        sys.addaudithook(self._audit)  # there is no way to remove one

    def end(self) -> None:
        self._on = False

    def verify(self) -> None:
        """Fail if anything was refused since the last call."""
        refused, self.refused = self.refused, []
        if refused:
            raise NotIsolated("\n".join(refused))

    def _audit(self, event: str, args: tuple[object, ...]) -> None:
        if event == "subprocess.Popen" and self._on:
            self._check(*args)

    def _check(self, executable, argv, _cwd, env) -> None:
        env = os.environ if env is None else env
        given = {os.fsdecode(name): os.fsdecode(value) for name, value in env.items()}
        words = [os.fsdecode(word) for word in argv]
        # Either can name the program: `executable` is what runs, whatever argv[0] says.
        for program in (os.fsdecode(executable), words[0]):
            if why := problem([program, *words[1:]], given, self._root):
                message = (
                    f"refused to start `{' '.join(words[:6])}` outside the scratch setup: {why}. "
                    "Use the `scratch` fixture, and drop a patch early with "
                    "`pytest.MonkeyPatch.context()`, not `monkeypatch.undo()`"
                )
                self.refused.append(message)
                raise NotIsolated(message)
