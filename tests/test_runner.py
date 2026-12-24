"""The default subprocess runner (spec §10, DEC-6)."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cheztui.runner import run, run_subprocess


async def test_returns_exit_code_and_output():
    done = await run_subprocess(["sh", "-c", "printf out; printf err >&2; exit 3"])
    assert done.argv == ("sh", "-c", "printf out; printf err >&2; exit 3")
    assert (done.returncode, done.stdout, done.stderr) == (3, b"out", b"err")


async def test_env_merges_over_the_process_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("CHEZTUI_TEST_KEPT", "kept")
    done = await run_subprocess(
        ["sh", "-c", 'printf "%s %s" "$CHEZTUI_TEST_KEPT" "$CHEZTUI_TEST_ADDED"; pwd'],
        env={"CHEZTUI_TEST_ADDED": "added"},
        cwd=tmp_path,
    )
    lines = done.stdout.decode().split("\n")
    assert lines[0].startswith("kept added")
    assert Path(lines[0].removeprefix("kept added")).samefile(tmp_path)


async def test_stdin_is_passed():
    done = await run_subprocess(["cat"], stdin=b"hello")
    assert done.stdout == b"hello"


async def test_missing_binary_raises_file_not_found():
    with pytest.raises(FileNotFoundError):
        await run_subprocess(["cheztui-no-such-binary"])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_cancelling_kills_the_child(tmp_path):
    pidfile = tmp_path / "pid"
    task = asyncio.create_task(
        run_subprocess(["sh", "-c", f'echo $$ > "{pidfile}"; exec sleep 30'])
    )
    for _ in range(3000):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.01)
    pid = int(pidfile.read_text())
    assert _alive(pid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # run_subprocess waited for the child, so it is reaped, not a zombie.
    assert not _alive(pid)


# Reads started beside one that fails, which are still starting when it does.
_FAILING = """
import asyncio, sys
from cheztui.runner import run, run_subprocess

async def fail(turns):
    for _ in range(turns):
        await asyncio.sleep(0)
    raise RuntimeError("the read failed")

async def main(turns):
    await asyncio.gather(fail(turns), *(run_subprocess(["sleep", "300"]) for _ in range(3)))

for turns in range(6):
    try:
        run(main(turns))
    except RuntimeError as e:
        print(e)
"""


def test_a_failure_while_other_processes_start_is_reported():
    # In a process of its own: unfixed, it hangs on Python 3.11 to 3.13 (#93).
    done = subprocess.run(
        [sys.executable, "-P", "-c", _FAILING], capture_output=True, text=True, timeout=60
    )
    assert (done.stdout, done.stderr) == ("the read failed\n" * 6, "")


def test_run_ends_the_processes_left_behind(tmp_path):
    pidfile = tmp_path / "pid"

    async def main() -> asyncio.Task[object]:
        command = f'echo $$ > "{pidfile}"; exec sleep 300'
        left = asyncio.create_task(run_subprocess(["sh", "-c", command]))
        while not (pidfile.exists() and pidfile.read_text().strip()):
            await asyncio.sleep(0.01)
        return left

    left = run(main())
    assert left.cancelled()
    assert not _alive(int(pidfile.read_text()))
