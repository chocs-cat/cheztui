"""Reads while a chezmoi write holds the persistent state's lock (spec §10)."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
from collections.abc import AsyncGenerator, Mapping, Sequence
from pathlib import Path

import pytest

from cheztui.chezmoi import Chezmoi, ChezmoiFailed
from cheztui.runner import Completed, run_subprocess
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_chezmoi import FakeChezmoi
from tests.fake_write import subcommand
from tests.test_tui import make_app
from tests.test_tui_actions import log_line, logged, settled, statuses, until, view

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


@requires_chezmoi
async def test_reads_and_previews_wait_for_another_programs_write(scratch: Scratch):
    target = scratch.home / ".a"
    target.write_text("a\n")
    scratch.run("add", str(target))
    scratch.commit_all("a")
    scratch.run("apply", "--force")  # chezmoi's persistent state exists from here on
    target.write_text("changed\n")

    refused: set[str] = set()

    async def runner(argv: Sequence[str], **kwargs) -> Completed:
        done = await run_subprocess(argv, **kwargs)
        if LOCKED.strip() in done.stderr:
            refused.add(subcommand(argv)[0])
        return done

    cz = scratch.chezmoi()
    cz.runner = runner
    async with outside_write(scratch, target) as release:
        reads = asyncio.gather(
            cz.status(),
            cz.dump(),
            cz.entry_state(),
            cz.diff(target),
            cz.source_path(),
            cz.verify(target),
        )
        preview = asyncio.ensure_future(cz.run("apply", "--dry-run", "--force", str(target)))
        async with asyncio.timeout(30):
            while len(refused) < 7 and not reads.done():
                await asyncio.sleep(0.01)
        assert refused == {"status", "dump", "state", "diff", "source-path", "verify", "apply"}
        assert not reads.done()
        assert not preview.done()
        release.touch()
        status, dump, state, diff, source, verified = await reads
        await preview
    assert status == []  # the write re-added the change
    assert dump[".a"].contents == "changed\n"
    assert target in state
    assert (diff, source, verified) == ("", scratch.source, True)


async def test_a_lock_held_past_the_wait_is_the_reads_error():
    runner = Locked()
    with pytest.raises(ChezmoiFailed, match="persistent state lock"):
        await Chezmoi(runner, lock_wait=0.2).status()
    assert runner.calls > 1


@pytest.mark.parametrize(
    "args", [("apply", "--force", "/h/a"), ("state", "delete"), ("git", "--", "status")]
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
