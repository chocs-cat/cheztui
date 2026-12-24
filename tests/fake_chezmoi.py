"""A fake chezmoi and git for TUI tests (spec §11, Fake).

`FakeChezmoi` extends the write path's `FakeWrite`, so one fake answers
chezmoi and git with one call log. It adds the reads: `--version`, `status`,
`managed` with and without each `--include`, with the watch set's
`--exclude=scripts` and with `--exclude=externals` or `--exclude=templates`,
`dump`, `state dump`, `cat`, `diff`, the write previews' dry runs and a
source's `execute-template` from a canned state, and git's branch and ahead/behind.
`drifted()` replays the recorded fixtures in `tests/fixtures/chezmoi/`, so it can't drift from what
real chezmoi prints; given a root, it puts them there and creates the
home's files, so `ops.eligibility` sees what chezmoi left.
Failures use `FakeWrite.fail`, and `FakeWrite.hold` makes a call wait on an
event.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from cheztui.chezmoi import go_quote
from cheztui.runner import Completed
from tests.fake_write import FakeWrite, subcommand
from tests.test_chezmoi_reads import ROOT, fixture

TEMPLATE_SOURCE = '{{ "tmpl" | upper }}\n{{ "more" | upper }}\n'
VERSION = "chezmoi version v2.60.0, commit 0123456789abcdef, built at 2025-01-01T00:00:00Z"


def _of_type(managed: str, dump: str, kind: str) -> str:
    """`managed --include` for one type, from the recorded `managed` and `dump`."""
    types = {name: entry["type"] for name, entry in json.loads(dump).items()}
    return json.dumps({k: v for k, v in json.loads(managed).items() if types.get(k) == kind})


@dataclass
class FakeChezmoi(FakeWrite):
    version: str | None = VERSION  # None: the binary is missing
    status: str = ""
    # By `--include` value; `"-scripts"` answers the watch set's `--exclude=scripts`.
    managed: dict[str | None, str] = field(default_factory=dict)
    unmanaged: set[Path] = field(default_factory=set)
    ignored: set[Path] = field(default_factory=set)  # of the unmanaged
    dump: str = "{}"
    state: str = '{"entryState": {}}'
    cat: dict[Path, bytes] = field(default_factory=dict)
    diff: dict[Path, str] = field(default_factory=dict)  # `chezmoi diff <target>`'s stdout
    sources: dict[Path, str] = field(default_factory=dict)  # a source's literal text
    # A write preview's stdout, by action then target (`<action> … --dry-run … <target>`).
    previews: dict[str, dict[Path, str]] = field(default_factory=dict)
    branch: str | None = "master"  # None: HEAD is detached
    counts: tuple[int, int] = (0, 0)  # ahead, behind; with an upstream only

    @classmethod
    def in_sync(cls, **kwargs) -> FakeChezmoi:
        return cls(**kwargs)

    @classmethod
    def drifted(cls, root: Path | None = None, **kwargs) -> FakeChezmoi:
        """The recorded fixtures, with `/scratch` paths in `dump-config` to match them.

        With `root`, `/scratch` becomes `root` in every fixture text, and the
        home's regular files are created there: every status row's target but
        the deleted `.gone` and the script. Tests that show `~` set `HOME` to
        `root / "home"`.
        """
        at = root if root is not None else ROOT

        def load(name: str) -> str:
            text = fixture(name)
            return text if root is None else text.replace(str(ROOT), str(root))

        home = at / "home"
        if root is not None:
            home.mkdir(parents=True, exist_ok=True)
            for name in (".both file", ".mine", ".tmplfile", ".tool"):
                (home / name).write_text(f"{name}\n")
        fake = cls(
            source=at / "source",
            dest=home,
            work_tree=at / "source",
            status=load("status.txt"),
            managed={
                None: load("managed.json"),
                "templates": load("managed-templates.json"),
                "-scripts": load("managed-no-scripts.json"),
                "encrypted": "{}",
                "externals": "{}",
                "dirs": _of_type(load("managed.json"), load("dump.json"), "dir"),
                "symlinks": _of_type(load("managed.json"), load("dump.json"), "symlink"),
                "scripts": _of_type(load("managed.json"), load("dump.json"), "script"),
            },
            dump=load("dump.json"),
            state=load("state-dump.json"),
            diff={Path(t): d for t, d in json.loads(load("diff.json")).items()},
            # The template row, as `build_drift` writes it.
            cat={home / ".tmplfile": b"TMPL\nMORE\n"},
            sources={at / "source" / "dot_tmplfile.tmpl": TEMPLATE_SOURCE},
            previews={
                action: {Path(t): out for t, out in outputs.items()}
                for action, outputs in json.loads(load("preview.json")).items()
            },
        )
        return replace(fake, **kwargs)

    def chezmoi_default(self, call: tuple[str, ...]) -> Completed:
        if call[1:] == ("--version",):
            if self.version is None:
                raise FileNotFoundError(call[0])
            return Completed(call, 0, f"{self.version}\n".encode(), b"")
        words = subcommand(call)
        out: str | bytes | None = None
        match words:
            case ("status", *_):
                out = self.status
            case ("managed", *args):
                include = next(
                    (a.split("=", 1)[1] for a in args if a.startswith("--include=")), None
                )
                if "--exclude=scripts" in args:
                    include = "-scripts"
                if "--exclude=templates" in args:
                    out = self._all_but("templates")
                elif "--exclude=externals" in args:
                    out = self.managed.get("-externals") or self._all_but("externals")
                else:
                    out = self.managed.get(include, "{}")
            case ("unmanaged", *args):
                out = "".join(f"{p}\0" for p in self._unmanaged(a for a in args if a[0] == "/"))
            case ("dump", *_):
                out = self.dump
            case ("state", "dump", *_):
                out = self.state
            case ("cat", target):
                out = self.cat.get(Path(target), b"")
            case ("diff", *_, target):
                out = self.diff.get(Path(target), "")
            case (action, *flags, target) if "--dry-run" in flags and action in self.previews:
                out = self.previews[action].get(Path(target))
            case ("execute-template", template):
                out = next(
                    (text for path, text in self.sources.items() if go_quote(path) in template), ""
                )
        if out is None:
            return super().chezmoi_default(call)
        return Completed(call, 0, out.encode() if isinstance(out, str) else out, b"")

    def _unmanaged(self, asked: Iterable[str]) -> set[Path]:
        """What `unmanaged` lists for each path: the entries under it, or the path
        itself when it is in one, unless a test ignores it."""
        found: set[Path] = set()
        for path in map(Path, asked):
            inside = any(path.is_relative_to(entry) for entry in self.unmanaged)
            found |= {path} if inside else {e for e in self.unmanaged if e.is_relative_to(path)}
        return found - self.ignored

    def _all_but(self, include: str) -> str:
        """`managed --exclude=<type>`: all but what `--include` for the type lists."""
        listed = json.loads(self.managed.get(None, "{}"))
        left_out = json.loads(self.managed.get(include, "{}"))
        return json.dumps({k: v for k, v in listed.items() if k not in left_out})

    def git_default(self, call: tuple[str, ...]) -> Completed:
        match call[3:]:
            case ("symbolic-ref", *_):
                if self.branch is None:
                    return Completed(call, 1, b"", b"")
                return Completed(call, 0, f"{self.branch}\n".encode(), b"")
            case ("rev-list", "--left-right", "--count", _):
                return Completed(call, 0, "{}\t{}\n".format(*self.counts).encode(), b"")
        return super().git_default(call)
