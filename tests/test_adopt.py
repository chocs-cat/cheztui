"""Adding and ignoring what chezmoi doesn't manage (spec §6 Adopt, §5 *Rules*; DEC-52)."""

from __future__ import annotations

import json
import os
from collections.abc import Collection
from pathlib import Path

import pytest

from cheztui import ops
from cheztui.config import Config, SecretsConfig
from cheztui.ops import AddFlag, CommandResult, UnmanagedEntry, WriteOps, WritePlan
from cheztui.runner import Completed
from cheztui.secrets import MASK
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import FakeWrite, subcommand
from tests.test_attributes import entries
from tests.test_script_ops import setup_age
from tests.test_special import committed
from tests.test_write import SECRET, head, live_ops, snapshot

ALWAYS = Config(Path("/c"), secrets=SecretsConfig(always_mask=("**/.env", "~/.hidden")))


def rows(home: Path, *names: str) -> list[UnmanagedEntry]:
    """What the view holds for each name; one that isn't there was a file."""
    return [UnmanagedEntry(home / n, ops.unmanaged_kind(home / n) or "file") for n in names]


def shown(plan: WritePlan) -> dict[str, ops.WriteEntry]:
    home = plan.preflight.dest_dir
    return {str(e.target.relative_to(home)): e for e in plan.entries}


def excluded(plan: WritePlan) -> dict[str, str | None]:
    return {name: e.excluded for name, e in shown(plan).items()}


async def ran(write: WriteOps, plan: WritePlan) -> CommandResult:
    assert not plan.blocked, plan.error
    (done,) = (await write.execute(plan, confirmed=True)).results
    return done


# --- What the picker offers --------------------------------------------------------------


def adopting(home: Path, *managed: str, encryption: bool = True) -> FakeWrite:
    """A chezmoi managing `managed`, that lists any other path it is asked about."""
    fake = FakeWrite(dest=home)

    def reply(argv, env):
        words = subcommand(argv)
        if words[0] == "managed":
            under = [Path(w) for w in words[1:] if w.startswith("/")]
            found = {
                n: {"absolute": str(home / n), "sourceAbsolute": "/s/x", "sourceRelative": "x"}
                for n in managed
                if not under or any((home / n).is_relative_to(u) for u in under)
            }
            return Completed(argv, 0, json.dumps(found).encode(), b"")
        if words[0] == "unmanaged":
            return Completed(argv, 0, b"".join(w.encode() + b"\0" for w in words[3:]), b"")
        if words[0] == "encrypt":
            return Completed(argv, 0 if encryption else 1, b"", b"")
        return None

    fake.reply(reply)
    return fake


FILE = ("template", "encrypt", "create")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    for name in ("app", "conf/app", "top"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "file").write_text("x\n")
    for link, to in (("link", "file"), ("dirlink", "app"), ("broken", "nowhere")):
        (tmp_path / link).symlink_to(to)
    os.mkfifo(tmp_path / "pipe")
    return tmp_path


@pytest.mark.parametrize(
    ("names", "managed", "offered"),
    [
        (["file"], [], FILE),
        (["app"], [], (*FILE, "exact")),  # its parent is the destination
        (["conf/app"], ["conf", "conf/x"], (*FILE, "exact")),
        (["conf/app"], [], FILE),  # DEC-52
        (["file", "app"], [], FILE),
        (["link"], [], (*FILE, "follow")),
        (["dirlink"], [], ()),
        (["broken"], [], ()),
        (["file", "link"], [], ()),  # the file can't take `follow`, the link needs it
        (["file", "pipe"], [], FILE),  # the pipe is left out
        (["pipe"], [], ()),
    ],
)
async def test_what_is_offered(home, names, managed, offered):
    found = await adopting(home, *managed).ops().read_add(rows(home, *names))
    assert found.offered == offered
    assert found.needs_follow == ("link" in names or names in (["dirlink"], ["broken"]))
    plain = await adopting(home, *managed, encryption=False).ops().read_add(rows(home, *names))
    assert plain.offered == tuple(f for f in offered if f != "encrypt")


async def test_a_dirty_tree_asks_chezmoi_nothing(home):
    fake = adopting(home)
    fake.auto_commit, fake.stray = True, ["stray"]
    found = await fake.ops().read_add(rows(home, "file"))
    plan = await fake.ops().prepare_add(rows(home, "file"))
    ignoring = await fake.ops().prepare_ignore_unmanaged(rows(home, "file"))
    assert (found.plan.blocked, plan.blocked, ignoring.blocked) == (True, True, True)
    assert found.offered == ()
    assert {c[0] for c in fake.chezmoi_calls} == {"dump-config"}


async def test_what_is_left_out_and_what_goes_with_a_directory(home):
    (home / "app" / "in").write_text("x\n")
    names = ("app", "app/in", "file", "top", "pipe", "gone")
    fake = adopting(home, "file", "top/managed")
    plan = await fake.ops().prepare_add(rows(home, *names))
    assert excluded(plan) == {
        "app": "chezmoi would add nothing",  # the fake's dry run prints nothing
        "app/in": "goes with " + ops.display_target(home / "app") + ", which is left out",
        "file": "chezmoi manages it now",
        "gone": "it is gone",
        "pipe": "not a file, a directory or a symlink",
        "top": "chezmoi manages something in it now",
    }
    assert (plan.commands, plan.needs_confirmation) == ((), True)


async def test_a_file_that_became_a_symlink_is_left_out(home):
    """The picker offered a file's flags, and the file was replaced meanwhile."""
    fake = adopting(home)
    chosen = rows(home, "file")
    assert "template" in (await fake.ops().read_add(chosen)).offered
    (home / "file").unlink()
    (home / "file").symlink_to("app")
    plan = await fake.ops().prepare_add(chosen, {"template"})
    assert excluded(plan) == {"file": "it can't take template"}
    (home / "file").unlink()
    (home / "target").write_text("x\n")
    (home / "file").symlink_to("target")
    plan = await fake.ops().prepare_add(chosen, {"template"})
    assert excluded(plan) == {"file": "a symlink takes template only along with follow"}
    assert plan.commands == ()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can search any directory")
async def test_a_link_into_a_directory_that_cant_be_searched(home):
    (home / "locked").mkdir()
    (home / "locked" / "f").write_text("x\n")
    (home / "into").symlink_to("locked/f")
    (home / "locked").chmod(0o600)
    try:
        found = await adopting(home).ops().read_add(rows(home, "into"))
        plan = await adopting(home).ops().prepare_add(rows(home, "into"), {"follow"})
    finally:
        (home / "locked").chmod(0o700)
    assert found.offered == ()
    assert excluded(plan) == {"into": "it can't take follow"}


# --- Live (real chezmoi and git, scratch setup) ------------------------------------------


def setup(scratch: Scratch) -> None:
    """Committed under auto-commit: `.managed/one` and an ignored name."""
    h = scratch.home
    for name in (".managed/one", ".managed/new/f", ".new/app/a", ".new/app/skip", ".file"):
        (h / name).parent.mkdir(parents=True, exist_ok=True)
        (h / name).write_text(f"{name}\n")
    scratch.run("add", str(h / ".managed" / "one"))
    (scratch.source / ".chezmoiignore").write_text("**/skip\n")
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)


def sources(scratch: Scratch) -> set[str]:
    tracked = scratch.git("ls-files").stdout.split()
    return {name for name in tracked if name not in (".chezmoiignore", "dot_managed/one")}


@requires_chezmoi
async def test_live_add_a_file_and_a_directory_in_one_commit(scratch: Scratch):
    setup(scratch)
    before = snapshot(scratch)
    write = live_ops(scratch)
    chosen = rows(scratch.home, ".new/app/a", ".new/app", ".file")
    plan = await write.prepare_add(chosen, {"template", "create"})
    assert snapshot(scratch) == before
    assert (plan.needs_confirmation, list(shown(plan))) == (
        True,
        [".file", ".new/app", ".new/app/a"],
    )
    assert "+.file" in (shown(plan)[".file"].diff or "")
    assert shown(plan)[".new/app"].warnings == ("leaves out what is ignored: skip",)
    assert shown(plan)[".new/app/a"].implied_by == scratch.home / ".new" / "app"
    (command,) = plan.commands
    assert command.argv[-5:] == (
        "add",
        "--template",
        "--create",
        str(scratch.home / ".file"),
        str(scratch.home / ".new" / "app"),
    )
    done = await ran(write, plan)
    assert (done.outcome, done.state) == ("ok", "committed"), done.error
    assert scratch.git("rev-parse", "HEAD~1").stdout == before[0]  # one commit
    added = {"create_dot_file.tmpl", "dot_new/app/create_a.tmpl"}
    assert (sources(scratch), set(committed(scratch))) == (added, added)
    assert {".file", ".new/app", ".new/app/a"} <= set(await entries(scratch))


@requires_chezmoi
async def test_live_what_became_managed_is_refused(scratch: Scratch):
    setup(scratch)
    write = live_ops(scratch)
    file = scratch.home / ".file"
    plan = await write.prepare_add(rows(scratch.home, ".file"))
    ignoring = await write.prepare_ignore_unmanaged(rows(scratch.home, ".file"))
    # During the preview: added elsewhere, as a template, and the target changed again.
    scratch.run("add", "--template", str(file))
    file.write_text("changed\n")
    before = snapshot(scratch)
    for stale in (plan, ignoring):
        done = await ran(write, stale)
        assert (done.outcome, done.error) == ("refused", "chezmoi manages ~/.file now")
    assert snapshot(scratch) == before
    again = await write.prepare_add(rows(scratch.home, ".file"))
    assert excluded(again) == {".file": "chezmoi manages it now"}


@requires_chezmoi
async def test_live_exact_never_reaches_a_parent(scratch: Scratch):
    setup(scratch)
    write = live_ops(scratch)
    under_managed, under_unmanaged = rows(scratch.home, ".managed/new", ".new/app")
    assert "exact" not in (await write.read_add([under_unmanaged])).offered
    plan = await write.prepare_add([under_unmanaged], {"exact"})
    assert excluded(plan) == {".new/app": "it can't take exact"}

    # An external's directory is listed as managed, and has no source to stay as it is.
    (scratch.root / "ext").write_text("x\n")
    external = scratch.source / ".chezmoiexternal.toml"
    url = (scratch.root / "ext").as_uri()
    external.write_text(f'[".new/tool"]\ntype = "file"\nurl = "{url}"\n')
    scratch.commit_all("an external")
    assert "exact" not in (await write.read_add([under_unmanaged])).offered
    external.unlink()
    scratch.commit_all("none")

    assert "exact" in (await write.read_add([under_managed])).offered
    plan = await write.prepare_add([under_managed], {"exact"})
    done = await ran(write, plan)
    assert done.outcome == "ok", done.error
    assert sources(scratch) == {"dot_managed/exact_new/f"}

    # The parent stops being managed during the preview.
    (scratch.home / ".managed" / "more").mkdir()
    (scratch.home / ".managed" / "more" / "f").write_text("x\n")
    plan = await write.prepare_add(rows(scratch.home, ".managed/more"), {"exact"})
    scratch.run("forget", "--force", str(scratch.home / ".managed"))
    before = snapshot(scratch)
    done = await ran(write, plan)
    assert (done.outcome, done.error) == ("refused", "chezmoi doesn't manage ~/.managed now")
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_the_preview_warns_and_shows_no_secret(scratch: Scratch):
    """A secret chezmoi finds, and an `always_mask` file: given directly, in a
    directory, behind a link; then `follow`, under an unmanaged parent."""
    setup(scratch)
    h = scratch.home
    (h / ".token").write_text(f'plain\ntoken = "{SECRET[:4]}{"aB3dE5gH7j" * 4}"\n')
    (h / ".new" / "app" / ".env").write_text("BODY\n")
    (h / ".new" / "skip").mkdir()
    (h / ".new" / "skip" / ".env").write_text("BODY\n")
    (h / ".hidden").write_text("BODY\n")
    (h / ".new" / "hop").symlink_to("../.hidden")
    (h / ".new" / "link").symlink_to("hop")
    write = WriteOps(scratch.chezmoi(), ALWAYS)

    async def add(name: str, *flags: AddFlag) -> tuple[str, str]:
        plan = await write.prepare_add(rows(h, name), flags)
        (entry,) = plan.entries
        assert entry.excluded is None, entry.excluded
        assert "BODY" not in repr(plan)
        assert "aB3dE5" not in repr(plan)
        return entry.diff or "", "\n".join(entry.warnings)

    diff, warnings = await add(".token")
    assert warnings.startswith("chezmoi found a possible secret: line 2 (")
    assert (MASK in diff, "+plain" in diff) == (True, False)
    clear = "added unencrypted, though always_mask covers it"
    assert (await add(".new/app"))[1] == f"{clear}: .env\nleaves out what is ignored: skip"
    assert (await add(".new/app/.env"))[1] == clear
    assert (await add(".new/link", "follow"))[1] == clear
    diff, warnings = await add(".new/link")  # the link itself: no contents to warn about
    assert (warnings, "+hop" in diff) == ("", True)
    # An ignored one isn't added, so there is nothing to warn about.
    ignored = "leaves out what is ignored: skip, skip"
    assert (await add(".new"))[1] == f"{clear}: app/.env\n{ignored}"

    plan = await write.prepare_add(rows(h, ".new/link"), {"follow", "template"})
    done = await ran(write, plan)
    assert done.outcome == "ok", done.error
    assert sources(scratch) == {"dot_new/link.tmpl"}
    assert (scratch.source / "dot_new" / "link.tmpl").read_text() == "BODY\n"


# Only chezmoi's own detector knows it: nothing in it matches cheztui's rules. Synthetic.
WEBHOOK = "https://hooks.slack" + ".com/services/T0ABCDEFG/B0ABCDEFG/" + "aB3dE5gH" * 3


@requires_chezmoi
async def test_live_a_secret_is_masked_whatever_the_name_holds(scratch: Scratch):
    setup(scratch)
    write = live_ops(scratch)
    for i, name in enumerate(("a\nb", "Icon\r", "u\u2028v", "x:3: y", "p\nchezmoi: q")):
        directory = scratch.home / f"dir{i}"
        directory.mkdir()
        for file in (scratch.home / name, directory / name):
            file.write_text(f"plain\nurl {WEBHOOK}\n")
        for chosen in (name, directory.name):
            plan = await write.prepare_add(rows(scratch.home, chosen))
            (entry,) = plan.entries
            assert entry.excluded is None, entry.excluded
            assert entry.masking == ("secret",), (chosen, entry)
            assert "B0ABCDEFG" not in repr(plan)
            assert "+plain" not in (entry.diff or "")
            if "chezmoi: " in name:  # it can't be told what this one says
                assert entry.warnings
                continue
            (warning,) = entry.warnings
            assert warning.startswith("chezmoi found a possible secret: ")
            assert "line 2 (" in warning


@requires_chezmoi
async def test_live_nothing_is_added_through_a_symlink(scratch: Scratch):
    """chezmoi would add the symlink as a file, then fail to put the entry under it."""
    setup(scratch)
    h = scratch.home
    (h / "real" / "bin").mkdir(parents=True)
    (h / "real" / "bin" / "tool").write_text("x\n")
    (h / ".local").symlink_to("real")
    before = snapshot(scratch)
    write = live_ops(scratch)
    why = "reached through a symlink: ~/.local"
    names = (".local/bin", ".local/bin/tool")
    plan = await write.prepare_add(rows(h, *names))
    assert (excluded(plan), plan.commands) == (dict.fromkeys(names, why), ())
    for name, dry_run in ((names[0], False), (names[1], False), (names[1], True)):
        refused = await write.add(h / name, dry_run=dry_run)
        assert isinstance(refused, ops.Refusal), refused
        assert refused.message == f"~/{name} is {why}"
    assert snapshot(scratch) == before
    assert excluded(await write.prepare_add(rows(h, ".local"))) == {".local": None}

    # The parent becomes a symlink during the preview.
    plan = await write.prepare_add(rows(h, ".new/app/a"))
    (h / ".new").rename(h / "moved")
    (h / ".new").symlink_to("moved")
    before = snapshot(scratch)
    done = await ran(write, plan)
    assert (done.outcome, done.error) == (
        "refused",
        "~/.new/app/a is reached through a symlink: ~/.new",
    )
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_exact_leaves_chezmoi_working(scratch: Scratch):
    """A pipe chezmoi doesn't ignore, in an exact directory, breaks `status` for good."""
    setup(scratch)
    h = scratch.home
    for name in ("top", "deep/sub", "fine/skip"):
        (h / name).mkdir(parents=True)
        os.mkfifo(h / name / "p")
    (h / "clean").mkdir()
    os.mkfifo(h / "fine" / "skip" / "other")
    for name in ("top", "deep", "fine", "clean"):
        (h / name / "f").write_text("x\n")
    write = live_ops(scratch)
    holds = "can't take exact: it holds a pipe, a socket or a device: "
    for name, pipe in (("top", "p"), ("deep", "sub/p")):
        assert (await write.read_add(rows(h, name))).offered == ("template", "create")
        plan = await write.prepare_add(rows(h, name), {"exact"})
        assert excluded(plan) == {name: holds + pipe}
    assert "exact" not in (await write.read_add(rows(h, "clean", "top"))).offered

    # One appears during the preview.
    plan = await write.prepare_add(rows(h, "clean"), {"exact"})
    os.mkfifo(h / "clean" / "late")
    before = snapshot(scratch)
    done = await ran(write, plan)
    assert (done.outcome, done.error) == ("refused", f"~/clean {holds}late")
    assert snapshot(scratch) == before

    assert "exact" in (await write.read_add(rows(h, "fine"))).offered
    done = await ran(write, await write.prepare_add(rows(h, "fine"), {"exact"}))
    assert (done.outcome, done.state) == ("ok", "committed"), done.error
    done = await ran(write, await write.prepare_add(rows(h, "top")))  # without exact: harmless
    assert (done.outcome, done.state) == ("ok", "committed"), done.error
    assert sources(scratch) == {"exact_fine/f", "top/f"}
    assert scratch.run("status").stdout == ""


@requires_chezmoi
async def test_live_encrypt(scratch: Scratch):
    setup(scratch)
    write = WriteOps(scratch.chezmoi(), ALWAYS)
    (scratch.home / ".hidden").write_text("BODY\n")
    chosen = rows(scratch.home, ".hidden")
    assert "encrypt" not in (await write.read_add(chosen)).offered
    setup_age(scratch)
    assert "encrypt" in (await write.read_add(chosen)).offered
    plan = await write.prepare_add(chosen, {"encrypt"})
    assert plan.entries[0].warnings == ()
    assert "BODY" not in repr(plan)
    done = await ran(write, plan)
    assert (done.outcome, done.state) == ("ok", "not committed"), done.error
    (source,) = scratch.source.glob("encrypted_*")
    assert await scratch.chezmoi().decrypt(source) == b"BODY\n"


@requires_chezmoi
async def test_live_nothing_is_written_in_a_dry_run(scratch: Scratch):
    setup(scratch)
    before = snapshot(scratch)
    write = live_ops(scratch, scratch.chezmoi(dry_run=True))
    chosen = rows(scratch.home, ".file", ".new/app")
    for plan in (
        await write.prepare_add(chosen, {"template"}),
        await write.prepare_ignore_unmanaged(chosen),
    ):
        done = await ran(write, plan)
        assert (done.outcome, done.state) == ("dry run", "dry run")
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_live_a_failed_dry_run_blocks_the_plan(scratch: Scratch):
    setup(scratch)
    scratch.config.write_text(scratch.config.read_text() + '[add]\n    secrets = "error"\n')
    (scratch.home / ".token").write_text(f"token = {SECRET[:4]}{'aB3dE5gH7j' * 4}\n")
    plan = await live_ops(scratch).prepare_add(rows(scratch.home, ".token"))
    assert (plan.blocked, plan.commands) == (True, ())
    assert plan.error
    assert "aB3dE5" not in repr(plan)


async def ignored(scratch: Scratch, names: Collection[str]) -> set[str]:
    there = [scratch.home / n for n in names]
    listed = await scratch.chezmoi().unmanaged(*there)
    return {n for n in names if scratch.home / n not in listed}


@requires_chezmoi
async def test_live_ignore(scratch: Scratch):
    setup(scratch)
    before = snapshot(scratch)
    write = live_ops(scratch)
    plan = await write.prepare_ignore_unmanaged(
        rows(scratch.home, ".new/app", ".new/app/a", ".file")
    )
    assert snapshot(scratch) == before
    assert plan.notes == ("chezmoi leaves it alone from now on. Nothing is deleted.",)
    assert shown(plan)[".new/app"].warnings == ("with everything in it: a, skip",)
    assert shown(plan)[".new/app/a"].implied_by is not None
    assert "+.new/app/**" in (shown(plan)[".new/app"].diff or "")
    done = await ran(write, plan)
    assert (done.outcome, done.state) == ("ok", "committed"), done.error
    assert head(scratch)[1] == "Update .chezmoiignore"
    assert (scratch.source / ".chezmoiignore").read_text() == "**/skip\n.file\n.new/app/**\n"
    names = (".file", ".new", ".new/app", ".new/app/a", ".managed/new")
    assert await ignored(scratch, names) == {".file", ".new/app", ".new/app/a"}


@requires_chezmoi
@pytest.mark.parametrize("beaten", ["!.file", "!.new/app"])
async def test_live_an_ignore_rule_that_loses_is_taken_back_out(scratch: Scratch, beaten: str):
    setup(scratch)
    file = scratch.source / ".chezmoiignore"
    file.write_bytes(f"x\r\n{beaten}\n# end".encode())
    scratch.commit_all("a rule that wins")
    before = snapshot(scratch)
    write = live_ops(scratch)
    done = await ran(
        write, await write.prepare_ignore_unmanaged(rows(scratch.home, ".file", ".new/app"))
    )
    assert (done.outcome, done.state, done.commit) == ("failed", "no commit", None)
    assert done.error == (
        f"chezmoi doesn't ignore ~/{beaten[1:]}: another rule wins, such as one starting with !;"
        " .chezmoiignore is as it was"
    )
    assert snapshot(scratch) == before
