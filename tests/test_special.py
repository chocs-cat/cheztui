"""chezmoi's special files on the write path (spec §5 Special files; DEC-43, DEC-51)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pytest

from cheztui import ops, special
from cheztui.config import Config, SecretsConfig
from cheztui.ops import CommandResult, WriteOps
from cheztui.runner import Completed
from cheztui.secrets import MASK
from cheztui.special import SpecialFile
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import FakeWrite, subcommand
from tests.test_ops import recording
from tests.test_write import SECRET, head, live_ops, snapshot

# --- Finding them (spec §6 Files) ------------------------------------------------------


def put(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")


def test_find(tmp_path: Path):
    special_ones = [
        ".chezmoi.toml.tmpl",
        ".chezmoidata/a.yaml",
        ".chezmoidata/deep/b.toml",
        ".chezmoidata.json",
        ".chezmoiexternal.toml.tmpl",
        ".chezmoiexternals/x.toml",
        ".chezmoiignore",
        ".chezmoiremove.tmpl",
        ".chezmoiscripts/run_once_a.sh",
        ".chezmoitemplates/part",
        ".chezmoiversion",
        "dot_d/.chezmoiexternal.yaml",
        "dot_d/sub/.chezmoiignore",
    ]
    put(
        tmp_path,
        *special_ones,
        # Not chezmoi's, not where it looks, or not the source root's.
        ".git/.chezmoiignore",
        ".other/.chezmoiignore",
        ".chezmoiignore.bak",
        ".chezmoiroot",
        "dot_a",
        "dot_d/.chezmoi.toml.tmpl",
        "dot_d/f",
    )
    (tmp_path / "linked").symlink_to(tmp_path / "dot_d")
    found = special.find(tmp_path)
    assert sorted(f.relative for f in found) == sorted(special_ones)
    assert all(f.path == tmp_path / f.relative for f in found)
    assert special.find(tmp_path / "missing") == ()


def test_the_body_is_masked_as_any_other(tmp_path: Path):
    put(tmp_path, ".chezmoidata.toml")
    file = SpecialFile(tmp_path / ".chezmoidata.toml", ".chezmoidata.toml")
    file.path.write_text(f'name = "x"\ntoken = "{SECRET}"\n')
    body = ops.special_body(SecretsConfig(), file, tmp_path)
    assert (SECRET in body.text, 'name = "x"' in body.text, body.masked) == (False, True, True)
    shown = ops.special_body(SecretsConfig(), file, tmp_path, reveal=True)
    assert (SECRET in shown.text, shown.masked) == (True, False)
    always = SecretsConfig(always_mask=("~/.chezmoidata.toml",))
    assert "name" not in ops.special_body(always, file, tmp_path).text


# --- The editor (spec §5: the one `chezmoi edit` would open) ----------------------------


@pytest.mark.parametrize(
    ("command", "args", "environ", "argv"),
    [
        ("", (), {}, ("vi", "/f")),
        ("", (), {"EDITOR": "ed", "VISUAL": "vis"}, ("vis", "/f")),
        ("", ("-z",), {"EDITOR": "ed"}, ("ed", "-z", "/f")),
        ("my ed", ("-z",), {"EDITOR": "ed"}, ("my ed", "-z", "/f")),
        ("", ("-z",), {"EDITOR": "ed -w"}, ("sh", "-c", 'ed -w "$@"', "sh", "-z", "/f")),
    ],
)
def test_the_editors_argv(command, args, environ, argv):
    assert special.editor_argv(Path("/f"), command, args, environ) == argv


# --- An edit's endings, unit (git goes through chezmoi) ----------------------------------


def writing(text: str | None, code: int = 0, also: Callable[[], object] | None = None):
    """An editor that writes `text` to the file (None: leaves it), then exits with `code`."""

    async def run(
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
    ) -> Completed:
        if text is not None:
            Path(argv[-1]).write_text(text)
        if also is not None:
            also()
        return Completed(tuple(argv), code, b"", b"")

    return run


async def edit(write: WriteOps, path: Path, editor) -> CommandResult:
    plan = await write.prepare_special(SpecialFile(path, path.name))
    assert not plan.needs_confirmation
    (done,) = (await write.execute(plan, confirmed=False, interactive_runner=editor)).results
    return done


def faked(tmp_path: Path, **kwargs) -> tuple[FakeWrite, Path]:
    """A fake whose git sees the file as changed once the editor has written it."""
    source = tmp_path.resolve()
    fake = FakeWrite(source=source, work_tree=source, auto_commit=True, **kwargs)
    path = source / ".chezmoiignore"
    path.write_text("old\n")

    def reply(argv: tuple[str, ...], env) -> Completed | None:
        words = subcommand(argv) if argv[0] == "chezmoi" else ()
        if words[:1] == ("managed",):
            return Completed(argv, 0, b"{}", b"")
        if words[:2] == ("generate", "git-commit-message"):
            return Completed(argv, 0, b"Update .chezmoiignore\n\n", b"")
        if "commit" in words:
            fake.commit("Update .chezmoiignore")
            fake.stray.clear()
        return None

    fake.reply(reply)
    return fake, path


def git_words(fake: FakeWrite) -> list[str]:
    """The git command of each `chezmoi git` call."""
    calls = [c for c in fake.chezmoi_calls if c[0] == "git"]
    return [next(w for w in c[2:] if not w.startswith("-")) for c in calls]


async def test_auto_push_commits_then_pushes(tmp_path: Path):
    fake, path = faked(tmp_path, auto_push=True)
    done = await edit(fake.ops(), path, writing("new\n", also=lambda: fake.stray.append(path.name)))
    assert (done.outcome, done.state) == ("ok", "committed")
    assert git_words(fake) == ["read-tree", "add", "add", "commit", "push"]
    assert all(c[1] == "--" for c in fake.chezmoi_calls if c[0] == "git")


@pytest.mark.parametrize(
    ("command", "error", "state"),
    [
        (
            "commit",
            "the commit failed: hook says no; the change is in the source, uncommitted",
            "not committed",
        ),
        ("push", "committed, but the push failed: hook says no", "committed"),
    ],
)
async def test_a_failed_commit_or_push_says_what_is_committed(tmp_path, command, error, state):
    fake, path = faked(tmp_path, auto_push=True)

    def reply(argv: tuple[str, ...], env) -> Completed | None:
        if argv[0] == "chezmoi" and subcommand(argv)[0] == "git" and command in argv:
            stderr = f"token = {SECRET}\nhook says no\nchezmoi: git: exit status 1\n"
            return Completed(argv, 1, b"", stderr.encode())
        return None

    fake.reply(reply)
    done = await edit(fake.ops(), path, writing("new\n", also=lambda: fake.stray.append(path.name)))
    assert (done.outcome, done.error, done.state) == ("failed", error, state)
    assert SECRET not in done.stderr
    assert "hook says no" in done.stderr
    assert path.read_text() == "new\n"


async def test_a_wholly_masked_file_still_says_what_is_on_disk(tmp_path: Path):
    fake, path = faked(tmp_path)
    fake.fail("managed", b"chezmoi: a secret line\n")
    settings = Config(Path("/c"), secrets=SecretsConfig(always_mask=(str(path),)))
    done = await edit(fake.ops(settings), path, writing("new\n"))
    assert done.error == (
        f"chezmoi can't read its source now: {MASK}; the change is kept, uncommitted"
    )


@pytest.mark.parametrize("code", [1, 0])
async def test_an_editor_that_fails_commits_nothing(tmp_path: Path, code):
    fake, path = faked(tmp_path)
    if code:
        editor = writing("new\n", code, also=lambda: fake.stray.append(path.name))
        error = "the editor exited 1; the change is kept, uncommitted"
    else:

        async def editor(argv, **kwargs):
            raise FileNotFoundError(2, "No such file or directory")

        error = "can't run the editor: No such file or directory"
    done = await edit(fake.ops(), path, editor)
    assert (done.outcome, done.error) == ("failed", error)
    assert git_words(fake) == []


async def test_cancelling_the_caller_still_commits(tmp_path: Path):
    fake, path = faked(tmp_path)
    write = fake.ops()
    plan = await write.prepare_special(SpecialFile(path, path.name))
    opened, close = asyncio.Event(), asyncio.Event()

    async def editor(argv, **kwargs) -> Completed:
        opened.set()
        await close.wait()
        path.write_text("new\n")
        fake.stray.append(path.name)
        return Completed(tuple(argv), 0, b"", b"")

    task = asyncio.create_task(write.execute(plan, confirmed=False, interactive_runner=editor))
    await opened.wait()
    task.cancel()
    close.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert git_words(fake)[-1] == "commit"


# --- Live (real chezmoi and git, scratch setup) ------------------------------------------


def setup(scratch: Scratch, root: str = "") -> Path:
    """A source with two files, committed under auto-commit; its `.chezmoiignore`."""
    top = scratch.source / root
    if root:
        top.mkdir()
        (scratch.source / ".chezmoiroot").write_text(f"{root}\n")
    (top / "dot_a").write_text("a\n")
    (top / "dot_b").write_text("b\n")
    path = top / ".chezmoiignore"
    path.write_text("README.md\n")
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)
    return path


def committed(scratch: Scratch) -> list[str]:
    """The files the last commit changed."""
    return scratch.git("show", "--name-only", "--format=").stdout.split()


@requires_chezmoi
@pytest.mark.parametrize("root", ["", "home"])
async def test_live_an_edit_is_committed_alone(scratch: Scratch, root: str):
    path = setup(scratch, root)
    found_root, found = await ops.special_files(scratch.chezmoi())
    assert (found_root, [f.path for f in found]) == (path.parent, [path])
    scratch.git("branch", "upstream")
    scratch.git("branch", "-u", "upstream")

    def others() -> None:
        # Changed while the editor is open: one staged, one not, one new.
        (path.parent / "dot_a").write_text("a2\n")
        scratch.git("add", "-A")
        (path.parent / "dot_b").write_text("b2\n")
        (path.parent / "dot_new").write_text("n\n")

    done = await edit(live_ops(scratch), path, writing("LICENSE\n", also=others))
    name = str(path.relative_to(scratch.source))
    assert (done.outcome, done.state, done.pushed) == ("ok", "committed", False)
    assert committed(scratch) == [name]
    assert head(scratch) == (done.commit.sha, done.commit.subject) if done.commit else False
    message = scratch.git("log", "-1", "--format=%B").stdout.strip()
    assert message == f"Update {name}"
    assert scratch.git("show", f"HEAD:{name}").stdout == "LICENSE\n"
    assert scratch.git("diff", "--cached", "--name-only").stdout.split() == [
        str((path.parent / "dot_a").relative_to(scratch.source))
    ]


@requires_chezmoi
async def test_live_a_custom_commit_message(scratch: Scratch):
    path = setup(scratch)
    with scratch.config.open("a") as f:
        f.write('    commitMessageTemplate = "dots: {{ len .chezmoi.status.Ordinary }} changed"\n')
    done = await edit(live_ops(scratch), path, writing("LICENSE\n"))
    assert done.commit is not None, done.error
    assert done.commit.subject == "dots: 1 changed"


@requires_chezmoi
async def test_live_without_auto_commit_it_waits(scratch: Scratch):
    path = setup(scratch)
    scratch.set_auto_commit(False)
    before = head(scratch)
    done = await edit(live_ops(scratch), path, writing("LICENSE\n"))
    assert (done.outcome, done.state, head(scratch)) == ("ok", "not committed", before)
    assert path.read_text() == "LICENSE\n"
    assert scratch.git("diff", "--cached", "--name-only").stdout == ""


@requires_chezmoi
async def test_live_nothing_changed_is_no_commit(scratch: Scratch):
    path = setup(scratch)
    before = head(scratch)
    stray = scratch.source / "stray"
    done = await edit(
        live_ops(scratch), path, writing(None, also=lambda: stray.write_text("elsewhere\n"))
    )
    # The other file is waiting, not this one.
    assert (done.outcome, done.state, head(scratch)) == ("ok", "no commit", before)


@requires_chezmoi
async def test_live_a_broken_edit_is_kept_and_put_right(scratch: Scratch):
    path = setup(scratch)
    before = head(scratch)
    write = live_ops(scratch)
    done = await edit(write, path, writing("[\n"))
    assert (done.outcome, done.state, head(scratch)) == ("failed", "not committed", before)
    assert done.error is not None
    assert "[: invalid pattern" in done.error
    assert done.error.endswith("; the change is kept, uncommitted")
    assert path.read_text() == "[\n"
    # Still found while chezmoi can't read its source.
    file = SpecialFile(path, ".chezmoiignore")
    assert (await ops.special_files(scratch.chezmoi()))[1] == (file,)

    # Its own change doesn't block it (DEC-51), left as it was or not; a second one does.
    again = await edit(write, path, writing(None))
    assert (again.outcome, path.read_text()) == ("failed", "[\n")
    (scratch.source / "stray").write_text("x\n")
    plan = await write.prepare_special(file)
    assert (plan.blocked, plan.preflight.stray) == (True, ("stray",))
    (scratch.source / "stray").unlink()
    plan = await write.prepare_special(file)
    assert not plan.blocked
    (scratch.source / "stray").write_text("x\n")
    (late,) = (await write.execute(plan, confirmed=False, interactive_runner=refuse)).results
    assert (late.outcome, late.stray) == ("refused", ("stray",))
    (scratch.source / "stray").unlink()

    done = await edit(write, path, writing("LICENSE\n"))
    assert (done.outcome, done.state) == ("ok", "committed")
    assert committed(scratch) == [".chezmoiignore"]
    assert scratch.git("status", "--porcelain").stdout == ""


async def refuse(argv, **kwargs) -> Completed:
    raise AssertionError(f"started {argv}")


@requires_chezmoi
async def test_live_dry_run_starts_no_editor(scratch: Scratch):
    path = setup(scratch)
    path.write_text("waiting\n")
    before = snapshot(scratch)
    cz, rec = recording(scratch)
    cz.dry_run = True
    write = live_ops(scratch, cz)
    done = await edit(write, path, refuse)
    assert (done.outcome, done.state) == ("dry run", "dry run")
    assert snapshot(scratch) == before
    # `chezmoi --dry-run git` runs git for real.
    assert not {"git", "generate"} & {subcommand(c)[0] for c in rec.calls}


@requires_chezmoi
async def test_live_a_symlink_is_left_alone(scratch: Scratch):
    path = setup(scratch)
    path.unlink()
    path.symlink_to(scratch.root / "elsewhere")
    (scratch.root / "elsewhere").write_text("x\n")
    scratch.commit_all("linked")
    plan = await live_ops(scratch).prepare_special(SpecialFile(path, path.name))
    assert ([e.excluded for e in plan.entries], plan.commands) == (["a symlink"], ())
    assert os.path.lexists(path)
