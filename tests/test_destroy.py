"""Destroy on the write path (spec §5 Destroy; DEC-44)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cheztui import ops
from cheztui.ops import WriteOps, WritePlan, eligibility
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import subcommand
from tests.test_attributes import entries, entry
from tests.test_ops import recording
from tests.test_write import head, live_ops, run_plan, snapshot


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (entry(".a"), None),
        (entry(".d", "dir", "dir"), None),
        (entry(".l", "symlink", "link"), None),
        (entry("s.sh", "script"), None),
        (entry(".e", "file", "ext", source=None), "an external"),
        (entry(".h", "dir", "dir", source=None), "no source"),
        (entry(".r", "remove", source=None), "no source"),
    ],
)
def test_eligibility(row, reason):
    assert eligibility("destroy", row) == reason


def setup(scratch: Scratch) -> None:
    files = {
        "dot_a": "a\n",
        "dot_b": "b\n",
        "dot_d/f": "f\n",
        "dot_d/sub/g": "g\n",
        "dot_d/run_in.sh": "#!/bin/sh\n",
        "symlink_dot_link": f"{scratch.root / 'else'}\n",
        "run_s.sh": "#!/bin/sh\n",
        "exact_dot_x/kept": "k\n",
    }
    for name, text in files.items():
        path = scratch.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (scratch.root / "else").mkdir()
    (scratch.root / "else" / "g").write_text("elsewhere\n")
    scratch.run("apply", "--force")
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)


async def destroy(write: WriteOps, scratch: Scratch, *names: str) -> WritePlan:
    rows = await entries(scratch)
    plan = await write.prepare("destroy", [rows[n] for n in names])
    assert not plan.blocked, plan.error
    return plan


@requires_chezmoi
async def test_live_destroy_a_file_and_a_directory(scratch: Scratch):
    setup(scratch)
    (scratch.source / ".chezmoiignore").write_text(".d/elsewhere\n")
    (scratch.source / "dot_d" / "elsewhere").write_text("another machine's\n")
    scratch.commit_all("ignored here")
    before = snapshot(scratch)
    write = live_ops(scratch)
    plan = await destroy(write, scratch, ".d", ".a", ".link", "s.sh")
    assert snapshot(scratch) == before
    # A script that will run comes first, as in Drift; the rest by target.
    shown = [(str(e.target.relative_to(scratch.home)), e.implied_by is None) for e in plan.entries]
    assert shown == [
        ("s.sh", True),
        (".a", True),
        (".d", True),
        (".d/f", False),
        (".d/in.sh", False),
        (".d/sub", False),
        (".d/sub/g", False),
        (".link", True),
    ]
    assert "-a" in (plan.entries[1].diff or "").splitlines()
    assert plan.entries[2].warnings == ("also deletes from the source: elsewhere",)
    assert "Other machines keep their copy" in plan.notes[0]
    (command,) = plan.commands
    names = ("s.sh", ".a", ".d", ".link")
    assert subcommand(command.argv) == (
        "destroy",
        "--force",
        *(str(scratch.home / n) for n in names),
    )
    (done,) = (await run_plan(write, plan)).results
    assert done.commit is not None
    assert done.commit.sha == head(scratch)[0]
    assert ops.command_line(done).startswith("destroyed 4 targets → ")
    assert sorted(p.name for p in scratch.home.iterdir()) == [".b", ".config", ".x"]
    assert set(await entries(scratch)) == {".b", ".x", ".x/kept"}
    assert (scratch.root / "else" / "g").read_text() == "elsewhere\n"
    recorded = await scratch.chezmoi().entry_state()
    assert scratch.home / ".a" not in recorded


def put(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("the only copy\n")


# What is in the way, by the entry it refuses: how it gets there, and what is named.
@requires_chezmoi
async def test_live_what_is_in_the_way_refuses_by_name(scratch: Scratch):
    setup(scratch)
    home, source = scratch.home, scratch.source
    (source / ".chezmoiignore").write_text(".d/sub/ignored\n")
    (source / ".chezmoiremove").write_text(".d/removed\n")
    (scratch.root / "ext").write_text("external\n")
    (source / ".chezmoiexternal.toml").write_text(
        f'[".x/deep/ext"]\ntype = "file"\nurl = "{(scratch.root / "ext").as_uri()}"\n'
    )
    scratch.commit_all("rules")
    for name in (".d/unmanaged", ".d/dir/file", ".d/sub/ignored", ".d/removed"):
        put(home / name)
    put(home / ".x" / "extra")  # chezmoi lists an exact directory's extras as managed
    (home / ".a").unlink()
    put(home / ".a" / "inside")
    (home / ".link").unlink()
    put(home / ".link" / "inside")
    put(home / "s.sh")  # chezmoi destroy s.sh would delete it
    before = snapshot(scratch)
    write = live_ops(scratch)
    plan = await destroy(write, scratch, ".a", ".b", ".d", ".d/f", ".link", ".x", "s.sh")
    unmanaged = "holds what chezmoi doesn't manage: "
    refused = {str(e.target.relative_to(home)): e.excluded for e in plan.entries}
    assert refused == {
        ".a": f"{unmanaged}inside",
        ".b": None,
        ".d": f"{unmanaged}dir, removed, sub/ignored, unmanaged",
        ".d/f": None,  # it can go on its own
        ".link": f"{unmanaged}inside",
        ".x": f"{unmanaged}extra; holds an external: deep/ext",
        "s.sh": "chezmoi doesn't manage what is at its path",
    }
    assert [c.targets for c in plan.commands] == [(home / ".b", home / ".d" / "f")]
    assert snapshot(scratch) == before
    only = await destroy(write, scratch, ".d")
    assert not only.commands
    assert only.needs_confirmation  # so the preview gives the reason


@requires_chezmoi
async def test_live_what_appears_after_the_preview_stops_the_command(scratch: Scratch):
    setup(scratch)
    cz, rec = recording(scratch)
    write = live_ops(scratch, cz)
    plan = await destroy(write, scratch, ".a", ".d")
    put(scratch.home / ".d" / "sub" / "late")
    before = snapshot(scratch)
    result = await write.execute(plan, confirmed=True)
    (done,) = result.results
    assert done.outcome == "refused"
    assert done.error == "~/.d holds what chezmoi doesn't manage: sub/late"
    assert snapshot(scratch) == before  # `.a` stays too: nothing in the command ran
    assert all("--dry-run" in c for c in rec.calls if subcommand(c)[0] == "destroy")


@requires_chezmoi
async def test_live_a_symlinks_destination_is_never_touched(scratch: Scratch):
    setup(scratch)
    sub = scratch.home / ".d" / "sub"
    (sub / "g").unlink()
    sub.rmdir()
    sub.symlink_to(scratch.root / "else")
    write = live_ops(scratch)
    plan = await destroy(write, scratch, ".d/sub/g")
    assert [e.excluded for e in plan.entries] == ["reached through a symlink: ~/.d/sub"]
    await run_plan(write, await destroy(write, scratch, ".d"))
    assert not os.path.lexists(scratch.home / ".d")
    assert (scratch.root / "else" / "g").read_text() == "elsewhere\n"


@requires_chezmoi
@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
async def test_live_a_directory_that_cannot_be_read_is_refused(scratch: Scratch):
    setup(scratch)
    write = live_ops(scratch)
    rows = await entries(scratch)
    sub = scratch.home / ".d" / "sub"
    sub.chmod(0o300)
    try:
        plan = await write.prepare("destroy", [rows[".d"]])
    finally:
        sub.chmod(0o755)
    assert plan.entries[0].excluded == "can't check what is in it: Permission denied"


@requires_chezmoi
async def test_live_dirty_auto_commit_blocks_destroy(scratch: Scratch):
    setup(scratch)
    row = (await entries(scratch))[".d"]
    (scratch.source / "stray").write_text("x\n")
    before = snapshot(scratch)
    cz, rec = recording(scratch)
    plan = await live_ops(scratch, cz).prepare("destroy", [row])
    assert plan.preflight.stray == ("stray",)
    assert plan.blocked
    assert "destroy" not in {subcommand(c)[0] for c in rec.calls}
    assert snapshot(scratch) == before
