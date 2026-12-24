"""Ignore rules on the write path (spec §5 *Rules*, §6 Files *Ignore*; DEC-43)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cheztui import special
from cheztui.config import Config, SecretsConfig
from cheztui.ops import CommandResult, WriteOps, WritePlan, eligibility
from cheztui.secrets import MASK
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import subcommand
from tests.test_attributes import entries, entry
from tests.test_ops import recording
from tests.test_special import committed
from tests.test_write import SECRET, head, live_ops, snapshot

# --- A rule's text ----------------------------------------------------------------------

# Every name chezmoi would otherwise read as something else; the live test below
# has it read each one.
AWKWARD = {
    "a*b": r"a\*b",
    "a?b": r"a\?b",
    "a[b]": r"a\[b\]",
    "a{b,c}": r"a\{b,c\}",
    "{{ x }}": r"\{\{ x \}\}",
    "a #b": r"a \#b",
    "#h": r"\#h",
    "!bang": r"\!bang",
    " lead": "[ ]lead",
    "trail ": "trail[ ]",
    "cr\r": "cr[\r]",
    "back\\slash": r"back\\slash",
    "**": r"\*\*",
}


def test_rules():
    assert {name: special.rule(name) for name in AWKWARD} == AWKWARD
    assert special.rule("d[1] ", everything_in_it=True) == r"d\[1\] /**"
    with pytest.raises(ValueError, match="line break"):
        special.rule("a\nb")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"", b"r\n"),
        (b"a\n", b"a\nr\n"),
        (b"a", b"a\nr\n"),
        (b"\xff\r\n", b"\xff\r\nr\n"),
    ],
)
def test_a_rule_goes_on_a_line_of_its_own(old, new):
    assert special.with_rules(old, ["r"]) == new


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (entry(".a"), None),
        (entry(".d", "dir", "dir"), None),
        (entry("s.sh", "script"), None),
        (entry(".e", "file", "ext", source=None), None),
        (entry(".r", "remove", source=None), None),
        (entry(".a\nb"), "its name has a line break"),
    ],
)
def test_eligibility(row, reason):
    assert eligibility("ignore", row) == reason


# --- Live (real chezmoi and git, scratch setup) ------------------------------------------


def setup(scratch: Scratch) -> Path:
    """Committed under auto-commit, everything applied; its `.chezmoiignore`, not there yet."""
    files = {
        "dot_a": "a\n",
        "dot_b": "b\n",
        "dot_d/f": "f\n",
        "dot_d/sub/g": "g\n",
        "dot_dd": "beside\n",
        "run_s.sh": "#!/bin/sh\n",
        ".chezmoiexternal.toml": (
            f'[".d/ext"]\ntype = "file"\nurl = "{(scratch.root / "ext").as_uri()}"\n'
        ),
    }
    (scratch.root / "ext").write_text("external\n")
    for name, text in files.items():
        path = scratch.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    scratch.run("apply", "--force")
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)
    return scratch.source / ".chezmoiignore"


async def ignore(write: WriteOps, scratch: Scratch, *names: str) -> WritePlan:
    rows = await entries(scratch)
    return await write.prepare_ignore([rows[n] for n in names])


async def ran(write: WriteOps, plan: WritePlan) -> CommandResult:
    (done,) = (await write.execute(plan, confirmed=True)).results
    return done


@requires_chezmoi
async def test_live_ignore_a_file_a_directory_and_a_script(scratch: Scratch):
    file = setup(scratch)
    before, listed = snapshot(scratch), await entries(scratch)
    home = {p: p.read_bytes() for p in scratch.home.rglob("*") if p.is_file()}
    write = live_ops(scratch)
    plan = await ignore(write, scratch, "s.sh", ".d/f", ".d", ".a")
    assert snapshot(scratch) == before
    assert plan.needs_confirmation
    assert "The target and its source both stay" in plan.notes[0]
    shown = {str(e.target.relative_to(scratch.home)): e for e in plan.entries}
    assert list(shown) == [".a", ".d", ".d/f", "s.sh"]
    assert shown[".d/f"].implied_by == scratch.home / ".d"
    assert shown[".d"].warnings == ("with everything in it: ext, f, sub, sub/g",)
    (command,) = plan.commands
    assert command.display == "add to ~/../source/.chezmoiignore: .a  .d/**  s.sh".replace(
        "~/..", str(scratch.root)
    )
    for e in plan.entries:
        assert [x for x in (e.diff or "").splitlines() if x[:1] == "+"][1:] == [
            "+.a",
            "+.d/**",
            "+s.sh",
        ]
    done = await ran(write, plan)
    assert (done.outcome, done.state) == ("ok", "committed"), done.error
    assert head(scratch)[1] == "Add .chezmoiignore"
    assert committed(scratch) == [".chezmoiignore"]
    assert file.read_text() == ".a\n.d/**\ns.sh\n"
    gone = {".a", ".d", ".d/ext", ".d/f", ".d/sub", ".d/sub/g", "s.sh"}
    assert set(listed) - set(await entries(scratch)) == gone
    # Nothing but the rules file changed, in either place.
    assert {p: p.read_bytes() for p in scratch.home.rglob("*") if p.is_file()} == home
    assert (scratch.source / "dot_d" / "f").exists()


@requires_chezmoi
async def test_live_awkward_names_hide_only_themselves(scratch: Scratch):
    file = setup(scratch)
    file.write_text("# no newline at the end")
    decoys = ("aXb", "ab", "ac", "x", "bang", "lead", "trail", "h", "a ", "cr", "backslash")
    for name in (*AWKWARD, *decoys):
        (scratch.source / name).write_text("x\n")
    (scratch.source / "two\nlines").write_text("x\n")
    scratch.run("apply", "--force")
    scratch.commit_all("awkward")
    listed = await entries(scratch)
    write = live_ops(scratch)
    plan = await ignore(write, scratch, *AWKWARD, "two\nlines")
    refused = [e for e in plan.entries if e.excluded is not None]
    assert [(e.target.name, e.excluded) for e in refused] == [
        ("two\nlines", "its name has a line break")
    ]
    done = await ran(write, plan)
    assert done.outcome == "ok", done.error
    assert set(listed) - set(await entries(scratch)) == set(AWKWARD)
    assert file.read_bytes().startswith(b"# no newline at the end\n")


@requires_chezmoi
@pytest.mark.parametrize("old", [b"x\n!.a\r\n# end", b"x\n{{ if true -}}\n!.a\n{{ end }}", None])
async def test_live_a_rule_that_loses_is_taken_back_out(scratch: Scratch, old: bytes | None):
    file = setup(scratch)
    if old is not None:
        file.write_bytes(old)
    else:  # a `!` rule in another file, so the rules file is created and goes again
        (scratch.source / "dot_d" / ".chezmoiignore").write_text("x\n!f\n")
    scratch.commit_all("a rule that wins")
    before = snapshot(scratch)
    write = live_ops(scratch)
    name = ".a" if old is not None else ".d/f"
    done = await ran(write, await ignore(write, scratch, name, ".b"))
    assert (done.outcome, done.state, done.commit) == ("failed", "no commit", None)
    assert done.error is not None
    assert done.error.startswith(f"chezmoi still manages ~/{name}")
    assert done.error.endswith("; .chezmoiignore is as it was")
    assert snapshot(scratch) == before
    assert file.exists() == (old is not None)


@requires_chezmoi
@pytest.mark.parametrize("old", [b"x\n# end", None])
async def test_live_a_rule_chezmoi_rejects_is_taken_back_out(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch, old: bytes | None
):
    file = setup(scratch)
    if old is not None:
        file.write_bytes(old)
        scratch.commit_all("rules")
    monkeypatch.setattr("cheztui.ops.rule", lambda *args, **kwargs: "[")
    before = snapshot(scratch)
    write = live_ops(scratch)
    done = await ran(write, await ignore(write, scratch, ".a"))
    assert (done.outcome, done.commit) == ("failed", None)
    assert done.error is not None
    assert done.error.startswith("chezmoi can't read its source with the rule: ")
    assert snapshot(scratch) == before
    assert file.exists() == (old is not None)


@requires_chezmoi
async def test_live_someone_elses_change_is_never_overwritten(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
):
    file = setup(scratch)
    scratch.set_auto_commit(False)
    file.write_text("x\n")
    write = live_ops(scratch)
    plan = await ignore(write, scratch, ".a")
    file.write_text("y\n")  # after the preview
    done = await ran(write, plan)
    assert (done.outcome, done.error) == ("refused", ".chezmoiignore changed after the preview")
    assert file.read_text() == "y\n"

    plan = await ignore(write, scratch, ".a")
    ineffective = write._ineffective

    async def meanwhile(targets):  # while chezmoi reads its source
        file.write_text("!.a\ntheirs\n")
        return await ineffective(targets)

    monkeypatch.setattr(write, "_ineffective", meanwhile)
    done = await ran(write, plan)
    assert done.error is not None
    assert "changed meanwhile" in done.error
    assert file.read_text() == "!.a\ntheirs\n"


@requires_chezmoi
async def test_live_without_auto_commit_the_rule_waits(scratch: Scratch):
    file = setup(scratch)
    scratch.set_auto_commit(False)
    before = head(scratch)
    write = live_ops(scratch)
    done = await ran(write, await ignore(write, scratch, ".a"))
    assert (done.outcome, done.state, head(scratch)) == ("ok", "not committed", before)
    # The next one goes under it, its preview showing only its own line.
    plan = await ignore(write, scratch, ".b")
    assert plan.preflight.warns
    assert "\n+.b" in (plan.entries[0].diff or "")
    assert "\n+.a" not in (plan.entries[0].diff or "")
    assert (await ran(write, plan)).outcome == "ok"
    assert file.read_text() == ".a\n.b\n"


@requires_chezmoi
async def test_live_nothing_is_written_when_blocked_or_dry(scratch: Scratch):
    file = setup(scratch)
    rows = await entries(scratch)
    before = snapshot(scratch)
    cz, rec = recording(scratch)
    cz.dry_run = True
    write = live_ops(scratch, cz)
    done = await ran(write, await ignore(write, scratch, ".a"))
    assert (done.outcome, done.state) == ("dry run", "dry run")
    assert snapshot(scratch) == before
    assert not {"git", "generate"} & {subcommand(c)[0] for c in rec.calls}
    # The rules file's own change blocks too: only an edit may take it along (DEC-51).
    file.write_text("x\n")
    plan = await live_ops(scratch).prepare_ignore([rows[".a"]])
    assert (plan.blocked, plan.preflight.stray, plan.commands) == (True, (".chezmoiignore",), ())
    assert (await live_ops(scratch).execute(plan, confirmed=True)).refused is not None
    assert file.read_text() == "x\n"


@requires_chezmoi
async def test_live_the_rules_file(scratch: Scratch):
    """The one that is there, `.tmpl` or not; never through a symlink; masked."""
    file = setup(scratch)
    template = file.with_name(".chezmoiignore.tmpl")
    template.write_text(f"token = {SECRET}\n")
    scratch.commit_all("a template")
    write = live_ops(scratch)
    plan = await ignore(write, scratch, ".a")
    assert SECRET not in (plan.entries[0].diff or "")
    assert MASK in (plan.entries[0].diff or "")
    always = Config(Path("/c"), secrets=SecretsConfig(always_mask=(str(template),)))
    whole = await ignore(WriteOps(scratch.chezmoi(), always), scratch, ".a")
    assert "+.a" not in (whole.entries[0].diff or "").splitlines()
    assert (await ran(write, plan)).outcome == "ok"
    assert (template.read_text().endswith("\n.a\n"), file.exists()) == (True, False)

    template.unlink()
    file.symlink_to(scratch.root / "elsewhere")
    (scratch.root / "elsewhere").write_text("x\n")
    scratch.commit_all("linked")
    plan = await ignore(write, scratch, ".b")
    assert (plan.blocked, plan.error) == (True, "can't use .chezmoiignore: it is a symlink")


@requires_chezmoi
async def test_live_an_entry_gone_since_is_left_out(scratch: Scratch):
    setup(scratch)
    rows = await entries(scratch)
    (scratch.source / "dot_a").unlink()
    scratch.commit_all("gone")
    plan = await live_ops(scratch).prepare_ignore([rows[".a"]])
    assert [e.excluded for e in plan.entries] == ["chezmoi doesn't manage it now"]
    assert not plan.commands
