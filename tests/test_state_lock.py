"""Reads, previews and writes while a chezmoi write holds the persistent state's lock
(spec §10)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from pathlib import Path

import pytest

from cheztui.chezmoi import Chezmoi, ChezmoiFailed
from cheztui.edit import spec_from_json
from cheztui.ops import (
    Drift,
    Refusal,
    ScriptResult,
    UnmanagedEntry,
    WriteOps,
    WritePlan,
    WriteResult,
    drift,
)
from cheztui.runner import Completed, run_subprocess
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_chezmoi import FakeChezmoi
from tests.fake_write import FakeWrite, subcommand
from tests.test_attributes import entries
from tests.test_tui import make_app
from tests.test_tui_actions import log_line, logged, settled, statuses, until, view
from tests.test_write import live_ops, row, snapshot

LOCKED = (
    b"chezmoi: timeout obtaining persistent state lock, is another instance of chezmoi running?\n"
)


class Locked:
    """A runner that fails as chezmoi does on the lock, `times` times or always."""

    def __init__(self, times: int | None = None) -> None:
        self.times = times
        self.calls = 0

    async def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
    ) -> Completed:
        self.calls += 1
        if self.times is None or self.calls <= self.times:
            return Completed(tuple(argv), 1, b"", LOCKED)
        return Completed(tuple(argv), 0, b"", b"")


@contextlib.asynccontextmanager
async def outside_write(scratch: Scratch, target: Path) -> AsyncGenerator[Path]:
    """Another program's `chezmoi re-add`, in its commit until the yielded file exists."""
    committing, release = scratch.root / "committing", scratch.root / "release"
    hook = scratch.source / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        f'#!/bin/sh\n: > "{committing}"\nuntil [ -e "{release}" ]; do sleep 0.05; done\n'
    )
    hook.chmod(0o755)
    scratch.set_auto_commit(True)
    write = await asyncio.create_subprocess_exec(
        *scratch.chezmoi().argv("re-add", str(target)),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(30):
            while not committing.exists():
                assert write.returncode is None, "the write ended without a commit"
                await asyncio.sleep(0.01)
        yield release
    finally:
        release.touch()
        await write.wait()


def refusals(cz: Chezmoi) -> list[str]:
    """Make `cz` list each command the lock refuses, in the list returned."""
    refused: list[str] = []

    async def runner(argv: Sequence[str], **kwargs) -> Completed:
        done = await run_subprocess(argv, **kwargs)
        if LOCKED.strip() in done.stderr:
            refused.append(subcommand(argv)[0])
        return done

    cz.runner = runner
    return refused


def setup(scratch: Scratch) -> Path:
    """`.a`, changed since it was added, for the outside write; `.b` and the
    directory `.d`, in sync; and `.new`, unmanaged."""
    h = scratch.home
    (h / ".d").mkdir()
    for name in (".a", ".b", ".d/x"):
        (h / name).write_text(f"{name}\n")
    scratch.run("add", *(str(h / name) for name in (".a", ".b", ".d")))
    scratch.commit_all("added")
    scratch.run("apply", "--force")  # chezmoi's persistent state exists from here on
    (h / ".new").write_text("new\n")
    (h / ".a").write_text("changed\n")
    return h / ".a"


@requires_chezmoi
async def test_reads_wait_for_another_programs_write(scratch: Scratch):
    target = setup(scratch)
    cz = scratch.chezmoi()
    refused = refusals(cz)
    async with outside_write(scratch, target) as release:
        reads = asyncio.gather(
            cz.status(),
            cz.dump(),
            cz.entry_state(),
            cz.diff(target),
            cz.source_path(),
            cz.verify(target),
        )
        async with asyncio.timeout(30):
            while len(set(refused)) < 6 and not reads.done():
                await asyncio.sleep(0.01)
        assert set(refused) == {"status", "dump", "state", "diff", "source-path", "verify"}
        assert not reads.done()
        release.touch()
        status, dump, state, diff, source, verified = await reads
    assert status == []  # the write re-added the change
    assert dump[".a"].contents == "changed\n"
    assert target in state
    assert (diff, source, verified) == ("", scratch.source, True)


Prepare = Callable[[WriteOps], Awaitable[WritePlan]]


async def forget(scratch: Scratch) -> Prepare:
    return lambda ops: ops.prepare(
        "forget", [row(scratch.home / ".b", source=scratch.source / "dot_b")]
    )


async def destroy(scratch: Scratch) -> Prepare:
    return lambda ops: ops.prepare(
        "destroy", [row(scratch.home / ".b", source=scratch.source / "dot_b")]
    )


async def re_add(scratch: Scratch) -> Prepare:
    (scratch.home / ".b").write_text("changed too\n")
    return lambda ops: ops.prepare(
        "re-add", [row(scratch.home / ".b", source=scratch.source / "dot_b")]
    )


async def add(scratch: Scratch) -> Prepare:
    return lambda ops: ops.prepare_add([UnmanagedEntry(scratch.home / ".new", "file")])


async def set_private(scratch: Scratch) -> Prepare:
    found = await entries(scratch)
    return lambda ops: ops.prepare_attributes([found[".b"]], {"private": True})


async def set_exact(scratch: Scratch) -> Prepare:
    found = await entries(scratch)
    return lambda ops: ops.prepare_attributes([found[".d"]], {"exact": True})


Action = Callable[[Scratch], Awaitable[Prepare]]


@requires_chezmoi
@pytest.mark.parametrize("action", [forget, add, set_private])
@pytest.mark.parametrize("edited", [True, False])
async def test_a_preview_that_waited_checks_the_tree_again(
    scratch: Scratch, action: Action, edited: bool
):
    target = setup(scratch)
    prepare = await action(scratch)
    cz = scratch.chezmoi()
    refused = refusals(cz)
    async with outside_write(scratch, target) as release:
        committed = snapshot(scratch)[0]
        preparing = asyncio.ensure_future(prepare(live_ops(scratch, cz)))
        async with asyncio.timeout(30):
            while not refused:
                await asyncio.sleep(0.01)
        assert not preparing.done()
        if edited:  # by hand, while the preview waits
            (scratch.source / "dot_b").write_text("by hand\n")
        release.touch()
        plan = await preparing
    head, porcelain, _ = snapshot(scratch)
    assert head == committed
    if edited:
        assert plan.blocked
        assert plan.preflight.stray == ("dot_b",)
        assert porcelain == " M dot_b\n"
        assert all(e.diff is None for e in plan.entries)
    else:
        assert not plan.blocked, plan.error
        assert plan.entries[0].diff
        assert porcelain == ""


@requires_chezmoi
@pytest.mark.parametrize("action", [add, set_exact, forget, destroy, re_add])
async def test_a_confirmed_write_refuses_without_waiting(scratch: Scratch, action: Action):
    target = setup(scratch)
    scratch.set_auto_commit(True)
    cz = scratch.chezmoi()
    ops = live_ops(scratch, cz)
    plan = await (await action(scratch))(ops)
    assert not plan.blocked, plan.error
    # `exact` asks chezmoi again before the write only about a pipe or the like.
    os.mkfifo(scratch.home / ".d" / "pipe")
    refused = refusals(cz)
    async with outside_write(scratch, target):
        before = snapshot(scratch)
        # The other write goes on until this block ends.
        (done,) = (await ops.execute(plan, confirmed=True)).results
        assert len(refused) == 1
        assert done.outcome == "refused"
        assert "persistent state lock" in (done.error or "")
        assert snapshot(scratch) == before
    assert snapshot(scratch) == before


@requires_chezmoi
async def test_a_scripted_edit_refuses_while_another_write_runs(scratch: Scratch):
    target = setup(scratch)
    scratch.set_auto_commit(True)
    ops = live_ops(scratch)
    execute = ops.execute
    spec = spec_from_json([{"op": "replace", "old": ".b", "new": "edited"}])
    async with contextlib.AsyncExitStack() as stack:
        before = []

        async def late(plan: WritePlan, *, confirmed: bool) -> WriteResult:
            # Planning would have waited: the other write starts once the edit is planned.
            await stack.enter_async_context(outside_write(scratch, target))
            before.append(snapshot(scratch))
            return await execute(plan, confirmed=confirmed)

        # Its own patch: undoing the fixture's would undo the scratch HOME with it.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ops, "execute", late)
            refused = await ops.edit(scratch.home / ".b", spec)
        assert isinstance(refused, Refusal), refused
        assert "persistent state lock" in refused.message
        assert [snapshot(scratch)] == before
    assert [snapshot(scratch)] == before
    done = await ops.edit(scratch.home / ".b", spec)
    assert isinstance(done, ScriptResult), done
    assert (done.error, done.verified) == (None, True)


def end_in_the_lock_check(cz: Chezmoi, release: Path, change: Callable[[], object]) -> None:
    """Make `change`, and end the outside write, while `cz` first waits for the lock:
    in the check for it, or in a dry run that no check came before."""
    runner = cz.runner

    async def during(argv: Sequence[str], **kwargs) -> Completed:
        if subcommand(argv)[0] not in ("source-path", "add") or release.exists():
            return await runner(argv, **kwargs)
        check = asyncio.ensure_future(runner(argv, **kwargs))
        change()
        release.touch()
        done = await check
        while LOCKED.strip() in done.stderr:  # the write took over chezmoi's second to end
            done = await runner(argv, **kwargs)
        return done

    cz.runner = during


@requires_chezmoi
async def test_a_destroy_spares_a_file_made_while_it_waited(scratch: Scratch):
    target = setup(scratch)
    scratch.set_auto_commit(True)
    cz = scratch.chezmoi()
    ops = live_ops(scratch, cz)
    directory = scratch.home / ".d"
    plan = await ops.prepare(
        "destroy", [row(directory, source=scratch.source / "dot_d", kind="dir")]
    )
    assert plan.commands, plan
    async with outside_write(scratch, target) as release:
        end_in_the_lock_check(
            cz, release, lambda: (directory / "notes").write_text("the other write's\n")
        )
        (done,) = (await ops.execute(plan, confirmed=True)).results
        assert release.exists()
    assert done.outcome == "refused", done
    assert "notes" in (done.error or "")
    assert (directory / "notes").read_text() == "the other write's\n"
    assert (directory / "x").exists()


@requires_chezmoi
@pytest.mark.parametrize("action", [forget, add, set_exact])
async def test_a_confirmed_write_commits_no_edit_made_while_it_waited(
    scratch: Scratch, action: Action
):
    target = setup(scratch)
    scratch.set_auto_commit(True)
    cz = scratch.chezmoi()
    ops = live_ops(scratch, cz)
    plan = await (await action(scratch))(ops)
    assert not plan.blocked, plan.error
    # What makes `exact` ask chezmoi, with a dry run that commits.
    os.mkfifo(scratch.home / ".d" / "pipe")
    async with outside_write(scratch, target) as release:
        committed = snapshot(scratch)[0]
        by_hand = scratch.source / "dot_d" / "x"
        end_in_the_lock_check(cz, release, lambda: by_hand.write_text("by hand\n"))
        (done,) = (await ops.execute(plan, confirmed=True)).results
        assert release.exists()
    assert snapshot(scratch)[:2] == (committed, " M dot_d/x\n")
    assert (done.outcome, done.stray) == ("refused", ("dot_d/x",))


@requires_chezmoi
async def test_exact_needs_no_free_lock_without_a_pipe(scratch: Scratch):
    target = setup(scratch)
    scratch.set_auto_commit(True)
    ops = live_ops(scratch)
    plan = await (await set_exact(scratch))(ops)
    async with outside_write(scratch, target):
        # The other write is in this hook already; the one below must not wait in it too.
        (scratch.source / ".git" / "hooks" / "post-commit").unlink()
        async with asyncio.timeout(30):
            (done,) = (await ops.execute(plan, confirmed=True)).results
    assert done.outcome == "ok", done
    assert (scratch.source / "exact_dot_d" / "x").exists()


async def test_a_preview_starts_over_whatever_waited():
    """Even a read: what was checked before it is as old as the wait."""
    fake = FakeWrite(auto_commit=True)
    locked = [True]

    def lock(argv, env):
        if subcommand(argv)[0] == "forget" and locked:
            locked.pop()
            fake.stray = ["by-hand"]
            return Completed(argv, 1, b"", LOCKED)
        return None

    fake.reply(lock)
    plan = await fake.ops().prepare("forget", [row(Path("/h/a"))])
    assert plan.blocked
    assert [words[0] for words in fake.writes] == ["forget"]  # the refused one only


async def test_a_preview_past_the_wait_fails_with_chezmois_error():
    fake = FakeWrite()
    fake.fail("forget", LOCKED)
    with pytest.raises(ChezmoiFailed, match="persistent state lock"):
        await fake.ops(lock_wait=0.2).prepare("forget", [row(Path("/h/a"))])
    assert len(fake.writes) > 1


async def test_drift_reads_status_again_when_a_later_read_waited():
    fake = FakeChezmoi.drifted()

    def lock(argv, env):
        if subcommand(argv)[0] == "dump" and fake.status:
            fake.status = ""  # the write put everything in sync
            return Completed(argv, 1, b"", LOCKED)
        return None

    fake.reply(lock)
    assert await drift(fake.chezmoi()) == Drift()


async def test_a_lock_held_past_the_wait_is_the_reads_error():
    runner = Locked()
    with pytest.raises(ChezmoiFailed, match="persistent state lock"):
        await Chezmoi(runner, lock_wait=0.2).status()
    assert runner.calls > 1


@pytest.mark.parametrize(
    "args",
    [
        ("apply", "--force", "/h/a"),
        ("add", "--dry-run", "/h/a"),  # it commits what is uncommitted by then
        ("state", "delete"),
        ("git", "--", "status"),
    ],
)
async def test_a_write_is_never_run_again(args):
    runner = Locked(times=1)
    with pytest.raises(ChezmoiFailed):
        await Chezmoi(runner).run(*args)
    assert runner.calls == 1


async def test_a_refresh_during_a_write_shows_its_rows_and_no_error(tmp_path):
    fake = FakeChezmoi.drifted()
    locked = True

    def lock(argv, env):
        if locked and subcommand(argv)[:1] == ("status",):
            return Completed(argv, 1, b"", LOCKED)
        return None

    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        rows = view(app).rows
        assert rows
        fake.reply(lock)
        before = statuses(fake)
        app.on_watch_due()
        await until(pilot, lambda: statuses(fake) >= before + 2)
        assert app.reading
        assert view(app).rows == rows  # the earlier rows stay up while it waits
        locked = False
        await settled(pilot)
        assert view(app).rows == rows
        assert log_line(app) == ""
        assert logged(app) == []
