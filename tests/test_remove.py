"""Deleting on every machine: `.chezmoiremove` rules (spec §5 *Rules*, §6 Adopt; DEC-46, DEC-53)."""

from __future__ import annotations

import os
import shutil
import socket
from pathlib import Path

import pytest

from cheztui import ops, special
from cheztui.config import AdoptConfig
from cheztui.ops import WriteOps, WritePlan
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import FakeWrite
from tests.test_adopt import excluded, ran, rows, shown
from tests.test_attributes import entries
from tests.test_ignore import AWKWARD
from tests.test_ops import recording
from tests.test_special import committed
from tests.test_write import head, live_ops, live_rows, snapshot

# --- A rule's text ----------------------------------------------------------------------

# Those an ignore rule escapes otherwise: here chezmoi keeps a backslash in a
# path component without a wildcard. The live test has it read each one.
RULES = {
    "a{b,c}": r"a\{b,c[\}]",
    "{{ x }}": r"\{\{ x [\}][\}]",
    "a #b": r"a [\#]b",
    "#h": r"[\#]h",
    "!bang": r"[\!]bang",
    "back\\slash": r"back[\\]slash",
    "a[b]": r"a\[b[\]]",
    "}#/{": r"[\}][\#]/\{",
}
NAMES = (*AWKWARD, "}#/{", "a]", "a}", "^x", "-dash", "~t")


def test_rules():
    assert {name: special.remove_rule(name) for name in RULES} == RULES
    for name in ("a*b", "a?b", " lead", "trail ", "cr\r"):
        assert special.remove_rule(name) == AWKWARD[name]
    with pytest.raises(ValueError, match="line break"):
        special.remove_rule("a\nb")


async def test_a_dirty_tree_asks_chezmoi_nothing(tmp_path):
    fake = FakeWrite(dest=tmp_path, auto_commit=True, stray=["stray"])
    (tmp_path / "f").write_text("x\n")
    plan = await fake.ops().prepare_remove(rows(tmp_path, "f"))
    assert (plan.blocked, plan.commands) == (True, ())
    assert {c[0] for c in fake.chezmoi_calls} == {"dump-config"}


# --- Live (real chezmoi and git, scratch setup) ------------------------------------------


def setup(scratch: Scratch) -> Path:
    """Committed under auto-commit; its `.chezmoiremove`, not there yet."""
    h = scratch.home
    for name in (".kept", ".file", ".dir/f", ".dir/sub/g", ".dir/skip", ".far/f"):
        (h / name).parent.mkdir(parents=True, exist_ok=True)
        (h / name).write_text(f"{name}\n")
    (h / ".link").symlink_to(".far")
    scratch.run("add", str(h / ".kept"))
    (scratch.source / ".chezmoiignore").write_text("**/skip\n")
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)
    return scratch.source / ".chezmoiremove"


async def remove(write: WriteOps, scratch: Scratch, *names: str) -> WritePlan:
    return await write.prepare_remove(rows(scratch.home, *names))


@requires_chezmoi
async def test_live_nothing_goes_until_it_is_applied(scratch: Scratch):
    file = setup(scratch)
    h = scratch.home
    before = snapshot(scratch)
    write = live_ops(scratch)
    plan = await remove(write, scratch, ".dir/f", ".link", ".file", ".dir")
    assert snapshot(scratch) == before
    assert plan.needs_confirmation
    (note,) = plan.notes
    assert "Every machine deletes its copy" in note
    assert shown(plan)[".dir"].warnings == ("with everything in it: f, skip, sub",)
    assert shown(plan)[".dir/f"].implied_by == h / ".dir"
    assert "\n+.dir\n" in (shown(plan)[".link"].diff or "")
    done = await ran(write, plan)
    assert (done.outcome, done.state) == ("ok", "committed"), done.error
    assert ops.command_line(done).startswith("set to delete 3 targets → ")
    assert (head(scratch)[1], committed(scratch)) == ("Add .chezmoiremove", [".chezmoiremove"])
    assert scratch.git("rev-parse", "HEAD~1").stdout == before[0]  # one commit
    assert file.read_text() == ".dir\n.file\n.link\n"
    assert scratch.git("status", "--porcelain").stdout == ""
    assert (h / ".dir" / "skip").exists()
    assert (h / ".file").exists()

    drifted = await live_rows(scratch)
    assert {n: r.columns for n, r in drifted.items()} == dict.fromkeys(
        (".dir", ".file", ".link"), " D"
    )
    plan = await write.prepare_apply_all(list(drifted.values()))
    assert [(e.selected, e.deletes) for e in plan.entries] == [(False, True)] * 3
    (done,) = (
        await write.execute(plan.with_selection(r.target for r in drifted.values()), confirmed=True)
    ).results
    assert done.outcome == "ok", done.error
    assert {p.name for p in h.iterdir()} == {".config", ".kept", ".far"}
    assert (h / ".far" / "f").read_text() == ".far/f\n"  # never what the link points at


@requires_chezmoi
async def test_live_awkward_names_remove_only_themselves(scratch: Scratch):
    file = setup(scratch)
    file.write_text("# no newline at the end")
    h = scratch.home
    decoys = ("aXb", "ab", "ac", "x", "bang", "lead", "trail", "h", "a ", "cr", "backslash", "a")
    for name in (*NAMES, *decoys, "two\nlines"):
        (h / name).parent.mkdir(exist_ok=True)
        (h / name).write_text("x\n")
    scratch.commit_all("a file")
    write = live_ops(scratch)
    plan = await remove(write, scratch, *NAMES, "two\nlines")
    assert {n: why for n, why in excluded(plan).items() if why is not None} == {
        "two\nlines": "its name has a line break"
    }
    done = await ran(write, plan)
    assert done.outcome == "ok", done.error
    assert file.read_bytes().startswith(b"# no newline at the end\n")
    assert set(await live_rows(scratch)) == set(NAMES)
    scratch.run("apply", "--force")
    assert not [n for n in NAMES if os.path.lexists(h / n)]
    assert all((h / n).exists() for n in (*decoys, "two\nlines", ".file", "}#"))


@requires_chezmoi
@pytest.mark.parametrize("rules", ["x\r\n!.file\n# end", None])
async def test_live_a_rule_that_loses_is_taken_back_out(scratch: Scratch, rules: str | None):
    file = setup(scratch)
    if rules is not None:
        file.write_bytes(rules.encode())
        scratch.commit_all("a rule that wins")
    write = live_ops(scratch)
    plan = await remove(write, scratch, ".file", ".link")
    if rules is None:  # an ignore rule that comes during the preview
        with (scratch.source / ".chezmoiignore").open("a") as f:
            f.write(".file\n")
        scratch.commit_all("ignored now")
    before = snapshot(scratch)
    done = await ran(write, plan)
    assert (done.outcome, done.state, done.commit) == ("failed", "no commit", None)
    assert done.error is not None
    assert done.error.startswith("chezmoi doesn't delete ~/.file: another rule wins")
    assert done.error.endswith("; .chezmoiremove is as it was")
    assert snapshot(scratch) == before
    assert file.exists() == (rules is not None)


@requires_chezmoi
@pytest.mark.parametrize(
    ("bad", "why"), [("[", "chezmoi can't read its source"), (".f*", "chezmoi would also delete")]
)
async def test_live_a_rule_that_does_something_else_is_taken_back_out(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch, bad: str, why: str
):
    setup(scratch)
    monkeypatch.setattr("cheztui.ops.remove_rule", lambda relative: bad)
    before = snapshot(scratch)
    write = live_ops(scratch)
    done = await ran(write, await remove(write, scratch, ".file"))
    assert done.outcome == "failed"
    assert (done.error or "").startswith(why)
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_what_is_left_out(scratch: Scratch):
    setup(scratch)
    h = scratch.home
    os.mkfifo(h / "pipe")
    sock = socket.socket(socket.AF_UNIX)
    cwd = Path.cwd()
    os.chdir(h)  # a socket's path has a short limit
    try:
        sock.bind("sock")
    finally:
        os.chdir(cwd)
        sock.close()
    plan = await remove(
        live_ops(scratch), scratch, "pipe", "sock", ".link/f", ".kept", "gone", ".dir/skip"
    )
    assert excluded(plan) == {
        ".dir/skip": "chezmoi ignores it now",
        ".kept": "chezmoi manages it now",
        ".link/f": "reached through a symlink: ~/.link",
        "gone": "it is gone",
        "pipe": "not a file, a directory or a symlink",
        "sock": "not a file, a directory or a symlink",
    }
    assert (plan.commands, plan.needs_confirmation) == ((), True)


OWN_SOURCE = "it would delete chezmoi's source on every machine"


@requires_chezmoi
@pytest.mark.parametrize("linked", ["chezmoi", ".local"])
async def test_live_the_way_to_a_symlinked_source_is_never_deleted(scratch: Scratch, linked: str):
    """The source is elsewhere here, but on another machine it may be right there."""
    setup(scratch)
    h = scratch.home
    given = h / ".local" / "share" / "chezmoi"
    if linked == "chezmoi":
        given.parent.mkdir(parents=True)
        given.symlink_to(scratch.source)
    else:
        (scratch.root / "disk" / "share").mkdir(parents=True)
        (scratch.root / "disk" / "share" / "chezmoi").symlink_to(scratch.source)
        (h / ".local").symlink_to(scratch.root / "disk")
    cz = scratch.chezmoi()
    cz.source = given
    names = (".local", ".local/share", ".local/share/chezmoi")
    before = snapshot(scratch)
    plan = await live_ops(scratch, cz).prepare_remove(rows(h, *names, ".link"))
    through = "reached through a symlink: ~/.local"
    below = OWN_SOURCE if linked == "chezmoi" else through
    assert excluded(plan) == {
        ".local": OWN_SOURCE,
        ".local/share": below,
        ".local/share/chezmoi": below,
        ".link": None,
    }
    assert snapshot(scratch) == before


ELSEWHERE = '{{ if env "ELSEWHERE" }}'  # false here, true on another machine
JOINS = "the template in {0} would change a rule added at its end: edit {0} in Files instead"


@requires_chezmoi
@pytest.mark.parametrize("action", ["remove", "ignore", "ignore unmanaged"])
@pytest.mark.parametrize(
    "rules",
    [
        f"{ELSEWHERE}d/{{{{ end -}}}}",
        "x\n{{- if env `ELSEWHERE` }}\nd/*\n!d/keep\n{{- end -}}\n",
        "# chezmoi:template:left-delimiter=<< right-delimiter=>>\n"
        "<< if env `ELSEWHERE` >>d/<< end ->>\n\n",
        f"# {{{{ now }}}}\n{ELSEWHERE}d/{{{{ end -}}}} \n",  # never renders twice the same
    ],
)
async def test_live_no_rule_joins_the_line_before_it_elsewhere(
    scratch: Scratch, action: str, rules: str
):
    setup(scratch)
    name = ".chezmoiremove" if action == "remove" else ".chezmoiignore"
    (scratch.source / name).write_text(rules)
    scratch.commit_all("a template")
    before = snapshot(scratch)
    write = live_ops(scratch)
    if action == "remove":
        plan = await remove(write, scratch, ".file", ".link")
    elif action == "ignore":
        plan = await write.prepare_ignore([(await entries(scratch))[".kept"]])
    else:
        plan = await write.prepare_ignore_unmanaged(rows(scratch.home, ".file", ".link"))
    assert set(excluded(plan).values()) == {JOINS.format(name)}
    assert plan.commands == ()
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_a_template_that_ends_its_line_still_takes_a_rule(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
):
    file = setup(scratch)
    old = "{{- if env `ELSEWHERE` }}\nd/*\n{{- end }}"
    file.write_text(old)
    (scratch.home / "d").mkdir()
    (scratch.home / "d" / "f").write_text("x\n")
    scratch.commit_all("a template")
    write = live_ops(scratch)
    done = await ran(write, await remove(write, scratch, ".file"))
    assert done.outcome == "ok", done.error
    assert file.read_text() == f"{old}\n.file\n"
    assert await ops.removed_targets(scratch.chezmoi()) == {scratch.home / ".file"}
    monkeypatch.setenv("ELSEWHERE", "1")
    assert await ops.removed_targets(scratch.chezmoi()) == {
        scratch.home / ".file",
        scratch.home / "d" / "f",
    }


@requires_chezmoi
async def test_live_chezmois_own_source_is_never_deleted(scratch: Scratch):
    """chezmoi would do as the rule says (DEC-54)."""
    setup(scratch)
    h = scratch.home
    inside = h / ".local" / "src"
    inside.parent.mkdir()
    shutil.copytree(scratch.source, inside)
    (inside / "notes").write_text("x\n")
    (h / ".way").symlink_to(".local")
    (h / ".by").symlink_to(".way")
    (h / ".other").symlink_to(".far")
    for source in (inside, h / ".way" / "src", h / ".by" / "src"):
        cz = scratch.chezmoi()
        cz.source = source
        names = (".local", ".way", ".local/src", ".other")
        plan = await live_ops(scratch, cz).prepare_remove(rows(h, *names))
        # A link chezmoi isn't told to go through is only a link.
        way = OWN_SOURCE if source != inside else None
        assert excluded(plan) == {
            ".local": OWN_SOURCE,
            ".local/src": OWN_SOURCE,
            ".way": way,
            ".other": None,
        }
    everything = ops.UnmanagedEntry(h, "dir")
    plan = await live_ops(scratch).prepare_remove([everything])
    assert plan.commands == ()


@requires_chezmoi
async def test_live_what_changes_during_the_preview(scratch: Scratch):
    setup(scratch)
    h = scratch.home
    write = live_ops(scratch)

    async def refused(name: str, plan: WritePlan) -> str | None:
        before = snapshot(scratch)
        done = await ran(write, plan)
        assert done.outcome == "refused"
        assert snapshot(scratch) == before
        return done.error

    plan = await remove(write, scratch, ".file")
    scratch.run("add", str(h / ".file"))
    assert await refused(".file", plan) == "chezmoi manages ~/.file now"

    plan = await remove(write, scratch, ".dir/f")
    (h / ".dir" / "f").unlink()
    assert await refused(".dir/f", plan) == "~/.dir/f is gone"
    (h / ".dir" / "f").mkdir()  # and all that would be in it
    assert await refused(".dir/f", plan) == "~/.dir/f changed after the preview"
    (h / ".dir" / "f").rmdir()
    os.mkfifo(h / ".dir" / "f")
    assert await refused(".dir/f", plan) == "~/.dir/f changed after the preview"

    plan = await remove(write, scratch, ".dir/sub")
    (h / ".dir").rename(h / "moved")
    (h / ".dir").symlink_to("moved")
    assert await refused(".dir/sub", plan) == "~/.dir/sub is reached through a symlink: ~/.dir"


@requires_chezmoi
async def test_live_a_rules_file_that_changes_just_before_the_write(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
):
    file = setup(scratch)
    write = live_ops(scratch)
    plan = await remove(write, scratch, ".file")
    removed = write._removed

    async def meanwhile():
        file.write_text("theirs\n")
        return await removed()

    monkeypatch.setattr(write, "_removed", meanwhile)
    done = await ran(write, plan)
    assert (done.outcome, done.error) == ("refused", ".chezmoiremove changed after the preview")
    assert file.read_text() == "theirs\n"


@requires_chezmoi
async def test_live_a_dry_run_writes_nothing(scratch: Scratch):
    setup(scratch)
    before = snapshot(scratch)
    cz, _ = recording(scratch)
    cz.dry_run = True
    write = live_ops(scratch, cz)
    done = await ran(write, await remove(write, scratch, ".file"))
    assert (done.outcome, done.state) == ("dry run", "dry run")
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_inside_a_removed_directory(scratch: Scratch):
    """chezmoi lists what is in it, and adding any of it would wedge chezmoi (DEC-53)."""
    setup(scratch)
    h = scratch.home
    os.mkfifo(h / ".dir" / "pipe")
    write = live_ops(scratch)
    adding = await write.prepare_add(rows(h, ".dir/f"))
    done = await ran(write, await remove(write, scratch, ".dir"))
    assert done.outcome == "ok", done.error
    assert scratch.run("status").stdout == " D .dir\n"  # the pipe in it breaks nothing

    config = AdoptConfig(("~",))
    cz = scratch.chezmoi()
    listed = {str(e.target.relative_to(h)) for e in await ops.unmanaged(cz, config)}
    assert listed == {".config", ".far", ".file", ".link"}
    assert await ops.unmanaged(cz, config, [h / ".dir", h / ".dir" / "f"]) == ()
    assert {e.target for e in (await ops.read_adopt(cz, config, ())).entries} == {
        h / n for n in listed
    }

    before = snapshot(scratch)
    rule = "which chezmoi deletes on its next apply, because of a rule in .chezmoiremove"
    for dry_run in (True, False):
        refused = await write.add(h / ".dir" / "f", dry_run=dry_run)
        assert refused == ops.Refusal(f"~/.dir/f is in ~/.dir, {rule}")
        refused = await write.add(h / ".dir", dry_run=dry_run)
        assert isinstance(refused, ops.Refusal)
        assert refused.message.startswith("chezmoi deletes ~/.dir on its next apply")
    done = await ran(write, adding)  # previewed before the rule was there
    assert (done.outcome, done.error) == ("refused", f"~/.dir/f is in ~/.dir, {rule}")
    for plan in (await write.prepare_add(rows(h, ".dir/f")), await remove(write, scratch, ".dir")):
        assert set(excluded(plan).values()) == {"a remove rule deletes it now"}
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_an_extra_in_an_exact_directory_can_still_be_added(scratch: Scratch):
    """chezmoi would delete it too, but adding it is what keeps it."""
    setup(scratch)
    h = scratch.home
    scratch.run("add", "--exact", str(h / ".far"))
    (h / ".far" / "extra").mkdir()
    (h / ".far" / "extra" / "f").write_text("x\n")
    assert await ops.removed_targets(scratch.chezmoi()) == frozenset()
    done = await live_ops(scratch).add(h / ".far" / "extra" / "f")
    assert isinstance(done, ops.ScriptResult)
    assert (done.error, done.verified) == (None, True)
