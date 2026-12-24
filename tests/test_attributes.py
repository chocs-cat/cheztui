"""Changing attributes on the write path (spec §6 Files *Attributes*; DEC-15, DEC-49, DEC-50)."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping

import pytest

from cheztui import ops
from cheztui.chezmoi import ChezmoiFailed
from cheztui.ops import Attribute, FileEntry, Kind, WriteOps, eligibility
from cheztui.runner import Completed
from cheztui.secrets import MASK
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import FakeWrite, H, S, subcommand
from tests.test_ops import recording
from tests.test_script_ops import setup_age
from tests.test_write import head, live_ops, run_plan, snapshot


def entry(name: str, kind: Kind = "file", *tags: str, source: str | None = "") -> FileEntry:
    path = None if source is None else S / (source or f"dot_{name[1:]}")
    return FileEntry(H / name, name, path, kind, tags)


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (entry(".a"), None),
        (entry(".d", "dir", "dir"), None),
        (entry("s.sh", "script"), None),
        (entry(".e", "file", "ext", source=None), "an external"),
        (entry(".h", "dir", "dir", source=None), "no source"),
        (entry(".r", "remove"), "removed by a rule"),
    ],
)
def test_eligibility(row: FileEntry, reason: str | None):
    assert eligibility("chattr", row) == reason


def answer(fake: FakeWrite, prints: Mapping[str, str]) -> None:
    """`chattr`'s stdout by modifier, for the whole call."""

    def reply(argv: tuple[str, ...], env) -> Completed | None:
        words = subcommand(argv)
        if words[0] != "chattr":
            return None
        modifiers = words[words.index("--") + 1]
        return Completed(argv, 0, prints.get(modifiers, "").encode(), b"")

    fake.reply(reply)


async def test_a_name_that_matches_no_entry_is_asked_about_alone():
    fake = FakeWrite()
    answer(fake, {"+template": "rename from what is this\n"})
    found = await fake.ops().read_attributes([entry(".a", "symlink"), entry(".b", "symlink")])
    assert found.state == (("template", False),)
    assert [c[-1] for c in fake.chezmoi_calls if c[0] == "chattr"] == ["/h/.b", "/h/.a", "/h/.b"]


async def test_a_blocked_tree_runs_no_chattr_and_no_change_writes_nothing():
    fake = FakeWrite(auto_commit=True, stray=["stray"])
    found = await fake.ops().read_attributes([entry(".a")])
    assert found.plan.blocked
    assert found.state == ()
    assert (await fake.ops().prepare_attributes([entry(".a")], {"private": True})).blocked
    fake.stray = []
    plan = await fake.ops().prepare_attributes([entry(".a")], {})
    assert not plan.commands
    assert [e.excluded for e in plan.entries] == ["nothing to change"]
    assert (await fake.ops().execute(plan, confirmed=True)).refused == "nothing is selected"
    assert fake.writes == []


async def test_what_the_type_cannot_take_is_never_run():
    fake = FakeWrite()
    with pytest.raises(ValueError, match="can't take"):
        await fake.ops().prepare_attributes([entry(".l", "symlink")], {"private": True})
    assert fake.writes == []


async def test_a_failed_probe_is_masked_whole():
    fake = FakeWrite()
    fake.fail("chattr", b"clear text\n")
    with pytest.raises(ChezmoiFailed) as info:
        await fake.ops().read_attributes([entry(".l", "symlink")])
    assert info.value.stderr.strip() == MASK


# --- Live ---------------------------------------------------------------------------


def setup_kinds(scratch: Scratch, auto_commit: bool = True) -> None:
    """One source per kind of entry, applied and committed."""
    files = {
        "dot_a": "a\n",
        "empty_dot_empty": " \n",
        "create_private_dot_made": "made\n",
        "modify_dot_mod": "#!/bin/sh\ncat\n",
        'dot_odd "é" name.tmpl': "x\n",
        "symlink_dot_link": "/nowhere\n",
        "exact_dot_x/kept": "k\n",
        "dot_d/f": "f\n",
        "dot_d/sub/g": "g\n",
        "run_once_before_s.sh": "#!/bin/sh\n",
        "run_onchange_t.sh.tmpl": "#!/bin/sh\n",
    }
    for name, text in files.items():
        path = scratch.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    scratch.run("apply", "--force")
    scratch.commit_all("setup")
    scratch.set_auto_commit(auto_commit)


async def entries(scratch: Scratch) -> dict[str, FileEntry]:
    return {e.relative: e for e in await ops.files(scratch.chezmoi())}


async def state(write: WriteOps, *rows: FileEntry) -> dict[Attribute, bool | None]:
    found = await write.read_attributes(rows)
    assert not found.plan.blocked
    return dict(found.state)


def sources(scratch: Scratch) -> set[str]:
    names = scratch.git("-c", "core.quotePath=false", "ls-files", "-z").stdout.split("\0")
    return {name for name in names if name}


@requires_chezmoi
async def test_live_state_by_kind(scratch: Scratch):
    setup_kinds(scratch)
    before = snapshot(scratch)
    rows = await entries(scratch)
    write = live_ops(scratch)
    plain = dict.fromkeys(("private", "readonly", "executable", "empty", "template"), False)
    # No encryption is configured, so none is offered.
    assert await state(write, rows[".a"]) == {**plain, "create": False}
    assert await state(write, rows[".empty"]) == {**plain, "empty": True, "create": False}
    # chezmoi doesn't take `empty` on a `create` file.
    made = {k: v for k, v in plain.items() if k != "empty"}
    assert await state(write, rows[".made"]) == {**made, "private": True, "create": True}
    # A `modify_` file can't be `empty`, and `create` would make it something else.
    assert await state(write, rows[".mod"]) == {k: v for k, v in plain.items() if k != "empty"}
    assert await state(write, rows[".link"]) == {"template": False}
    assert await state(write, rows[".x"]) == {"private": False, "readonly": False, "exact": True}
    assert await state(write, rows[".d"]) == {"private": False, "readonly": False, "exact": False}
    assert await state(write, rows["s.sh"]) == {
        "once": True,
        "onchange": False,
        "before": True,
        "after": False,
    }
    # Only what they share, mixed where they differ; nothing for a file and a script.
    odd = rows['.odd "é" name']
    assert await state(write, rows[".a"], odd, rows[".empty"]) == {
        **plain,
        "empty": None,
        "template": None,
        "create": False,
    }
    script = await write.read_attributes([rows["t.sh"]])
    assert [e.excluded for e in script.plan.entries] == [ops.TEMPLATE_SCRIPT]  # DEC-50
    assert script.state == ()
    assert await state(write, rows[".made"], rows[".d"]) == {"private": None, "readonly": False}
    assert await state(write, rows[".a"], rows["s.sh"]) == {}
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_changes_are_committed_and_read_back(scratch: Scratch):
    setup_kinds(scratch)
    rows = await entries(scratch)
    write = live_ops(scratch)
    # `.made` is private already and stays `create`, which nobody touched.
    chosen = [rows[".made"], rows[".a"], rows["t.sh"]]
    plan = await write.prepare_attributes(chosen, {"executable": True, "private": True})
    assert [(e.target.name, e.excluded is None) for e in plan.entries] == [
        (".a", True),
        (".made", True),
        ("t.sh", False),
    ]
    assert "rename to private_executable_dot_a" in (plan.entries[0].diff or "")
    assert plan.notes == ("Only the source changes; the target follows on the next apply.",)
    (done,) = (await run_plan(write, plan)).results
    assert subcommand(plan.commands[0].argv)[:3] == ("chattr", "--", "+executable,+private")
    assert done.commit is not None
    assert done.commit.sha == head(scratch)[0]
    assert ops.command_line(done).startswith("changed attributes of 2 targets → ")
    assert {"private_executable_dot_a", "create_private_executable_dot_made"} <= sources(scratch)
    assert "run_onchange_t.sh.tmpl" in sources(scratch)
    assert (scratch.home / ".a").stat().st_mode & 0o777 == 0o644  # until the next apply

    rows = await entries(scratch)
    changes: tuple[tuple[str, dict[Attribute, bool]], ...] = (
        (".x", {"exact": False}),
        (".a", {"create": True}),
        (".d/sub/g", {"empty": True, "template": True}),
        (".d", {"exact": True, "private": True}),
        (".empty", {"empty": False}),
        (".made", {"create": False}),
        ("s.sh", {"onchange": True, "once": False, "before": False}),
    )
    for name, change in changes:
        await run_plan(write, await write.prepare_attributes([rows[name]], change))
    rows = await entries(scratch)
    for name, change in changes:
        now = await state(write, rows[name])
        assert {a: now[a] for a in change} == change, name
    assert {
        "exact_private_dot_d/f",
        "dot_x/kept",
        "exact_private_dot_d/sub/empty_g.tmpl",
        "create_private_executable_dot_a",
        "dot_empty",
        "private_executable_dot_made",
        "run_onchange_s.sh",
    } <= sources(scratch)


@requires_chezmoi
async def test_live_warnings_say_what_the_next_apply_deletes(scratch: Scratch):
    setup_kinds(scratch)
    (scratch.source / ".chezmoiignore").write_text(".d/ignored\n")
    scratch.commit_all("ignore")
    home = scratch.home
    for name in ("mine", "ignored", "sub/deeper"):
        (home / ".d" / name).write_text("x\n")
    rows = await entries(scratch)
    write = live_ops(scratch)

    async def warnings(change: Mapping[Attribute, bool], *names: str) -> list[tuple[str, ...]]:
        plan = await write.prepare_attributes([rows[n] for n in names], change)
        assert not plan.blocked, plan.error
        return [e.warnings for e in plan.entries]

    exact = await write.prepare_attributes([rows[".d"], rows[".x"]], {"exact": True})
    assert [e.warnings for e in exact.entries] == [("the next apply deletes from it: mine",), ()]
    assert await warnings({"empty": False}, ".a", ".empty") == [
        (),
        ("empty: the next apply deletes it",),
    ]
    assert await warnings({"private": True}, ".d") == [()]
    # And it is what the apply does.
    await run_plan(write, exact)
    await run_plan(write, await write.prepare_attributes([rows[".empty"]], {"empty": False}))
    scratch.run("apply", "--force", str(home / ".d"), str(home / ".empty"))
    assert {p.name for p in (home / ".d").iterdir()} == {"f", "sub", "ignored"}
    assert (home / ".d" / "sub" / "deeper").exists()
    assert not (home / ".empty").exists()


@requires_chezmoi
async def test_live_exact_leaves_chezmoi_working(scratch: Scratch):
    """A pipe chezmoi doesn't ignore, directly in an exact directory, breaks `status`."""
    setup_kinds(scratch)
    for name in ("dot_ok/sub/f", "dot_ok/t.tmpl", "dot_gone/f", "dot_via/f"):
        path = scratch.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
    (scratch.source / ".chezmoiignore").write_text(".ok/skip\n")
    scratch.run("apply", "--force")
    scratch.commit_all("more")
    h = scratch.home
    rows = await entries(scratch)
    (h / ".ok" / "t").write_text("drifted\n")  # adding `.ok` whole would prompt
    for name in (".d/p", ".ok/skip", ".ok/sub/p", ".x/p"):
        os.mkfifo(h / name)
    shutil.rmtree(h / ".gone")
    (h / ".via").rename(h / "real")
    (h / ".via").symlink_to("real")
    os.mkfifo(h / "real" / "p")  # chezmoi reads an exact directory through a symlink
    write = live_ops(scratch)
    holds = "can't take exact: it holds a pipe, a socket or a device: p"
    for name in (".d", ".via"):
        assert "exact" not in await state(write, rows[name])
        plan = await write.prepare_attributes([rows[name], rows[".ok"]], {"exact": True})
        assert {e.target.name: e.excluded for e in plan.entries} == {name: holds, ".ok": None}
        assert [c.targets for c in plan.commands] == [(h / ".ok",)]
    # The way out of one that is exact already.
    assert (await state(write, rows[".x"]))["exact"] is True
    await run_plan(write, await write.prepare_attributes([rows[".x"]], {"exact": False}))

    chosen = [rows[".gone"], rows[".ok"]]
    assert (await state(write, *chosen))["exact"] is False
    plan = await write.prepare_attributes(chosen, {"exact": True})
    os.mkfifo(h / ".ok" / "p")  # one appears during the preview
    before = snapshot(scratch)
    (refused,) = (await write.execute(plan, confirmed=True)).results
    assert (refused.outcome, refused.error) == ("refused", f"~/.ok {holds}")
    assert snapshot(scratch) == before
    (h / ".ok" / "p").unlink()
    await run_plan(write, plan)
    assert {"exact_dot_gone/f", "exact_dot_ok/sub/f"} <= sources(scratch)
    scratch.run("status")


@requires_chezmoi
async def test_live_dirty_auto_commit_blocks_the_probes(scratch: Scratch):
    setup_kinds(scratch)
    row = (await entries(scratch))[".a"]
    (scratch.source / "stray").write_text("x\n")
    before = snapshot(scratch)
    cz, rec = recording(scratch)
    write = live_ops(scratch, cz)
    assert (await write.read_attributes([row])).plan.preflight.stray == ("stray",)
    assert (await write.prepare_attributes([row], {"empty": False})).blocked
    assert {subcommand(c)[0] for c in rec.calls} == {"dump-config"}
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_reads_under_a_source_root(scratch: Scratch):
    """chezmoi names a source from the working tree, not from `.chezmoiroot`."""
    (scratch.source / ".chezmoiroot").write_text("home\n")
    (scratch.source / "home").mkdir()
    for name in ("dot_a", "private_dot_b"):
        (scratch.source / "home" / name).write_text("x\n")
    scratch.commit_all("root")
    rows = await entries(scratch)
    cz, rec = recording(scratch)
    found = await state(live_ops(scratch, cz), rows[".a"], rows[".b"])
    assert found["private"] is None
    assert found["readonly"] is False
    probes = [subcommand(c) for c in rec.calls if subcommand(c)[0] == "chattr"]
    assert sum("+readonly" in c for c in probes) == 1  # both in one call


@requires_chezmoi
async def test_live_encryption(scratch: Scratch):
    setup_age(scratch)
    target = scratch.home / ".secret"
    target.write_text("hunter2\n")
    (scratch.home / ".plain").write_text("swordfish\n")
    (scratch.source / "modify_dot_mod").write_text("#!/bin/sh\ncat\n")
    scratch.run("add", "--encrypt", str(target))
    scratch.run("add", str(scratch.home / ".plain"))
    scratch.commit_all("setup")
    rows = await entries(scratch)
    write = live_ops(scratch)
    assert (await state(write, rows[".secret"]))["encrypted"] is True
    assert (await state(write, rows[".plain"]))["encrypted"] is False
    assert "encrypted" not in await state(write, rows[".mod"])
    both = await write.read_attributes([rows[".secret"], rows[".plain"]])
    assert dict(both.state)["encrypted"] is None
    assert "hunter2" not in repr(both)

    plan = await write.prepare_attributes([rows[".plain"]], {"encrypted": True})
    assert "swordfish" not in repr(plan)
    assert MASK in (plan.entries[0].diff or "")
    await run_plan(write, plan)
    assert (scratch.source / "encrypted_dot_plain.age").exists()
    plan = await write.prepare_attributes([rows[".secret"]], {"encrypted": False})
    assert "hunter2" not in repr(plan)
    assert plan.entries[0].warnings == ("puts its contents in the repo in clear text",)
    result = await run_plan(write, plan)
    assert "hunter2" not in repr(result)
    assert (scratch.source / "dot_secret").read_text() == "hunter2\n"
