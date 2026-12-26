"""The default subprocess runner (spec §10, DEC-6)."""

import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from cheztui.runner import Guard, run, run_subprocess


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
from cheztui.runner import Guard, run, run_subprocess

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


@pytest.mark.usefixtures("scratch")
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


# --- A helper the child leaves running, which holds its stdout and stderr (#126) ----------


@pytest.fixture
def helper(tmp_path):
    """The shell command that starts one, and its pid once it has started."""
    pidfile = tmp_path / "helper"
    yield f'sleep 30 & echo $! > "{pidfile}.new"; mv "{pidfile}.new" "{pidfile}"', pidfile
    if pidfile.exists() and _alive(pid := int(pidfile.read_text())):
        os.kill(pid, signal.SIGKILL)


def test_a_helper_left_running_is_not_waited_for(helper):
    start, pidfile = helper
    # More than a pipe holds, with the end written just before the exit.
    command = f"{start}; head -c 300000 /dev/zero; printf end; printf err >&2; exit 3"
    done = run(run_subprocess(["sh", "-c", command]))
    assert _alive(int(pidfile.read_text()))
    assert done.returncode == 3
    assert done.stdout == bytes(300000) + b"end"
    assert done.stderr == b"err"


def test_a_helper_of_a_cancelled_process_is_not_waited_for(helper):
    start, pidfile = helper

    async def main() -> asyncio.Task[object]:
        left = asyncio.create_task(run_subprocess(["sh", "-c", f"{start}; exec sleep 30"]))
        while not pidfile.exists():
            await asyncio.sleep(0.01)
        return left

    assert run(main()).cancelled()
    assert _alive(int(pidfile.read_text()))


async def test_a_helper_can_go_on_writing(helper, tmp_path):
    _, pidfile = helper
    go, wrote = tmp_path / "go", tmp_path / "wrote"
    # More than a pipe holds: it neither blocks nor fails once the output was taken.
    wait = f'n=0; while [ ! -e "{go}" ] && [ $n -lt 1000 ]; do sleep 0.01; n=$((n+1)); done'
    late = f'{wait}; head -c 300000 /dev/zero && : > "{wrote}"'
    command = f'({late}) & echo $! > "{pidfile}"; printf out'
    done = await run_subprocess(["sh", "-c", command])
    assert done.stdout == b"out"
    go.touch()
    async with asyncio.timeout(30):
        while not wrote.exists():
            await asyncio.sleep(0.01)


# --- A guarded process (DEC-55) -------------------------------------------------


async def test_a_stop_ends_what_ignores_being_asked_to(tmp_path, monkeypatch):
    monkeypatch.setattr("cheztui.runner._TERM_WAIT", 0.1)
    pidfile = tmp_path / "pid"
    stubborn = f"trap '' TERM; echo $$ > '{pidfile}'; while :; do sleep 0.05; done"
    guard = Guard(lambda guard: None)
    with guard.protecting():
        task = asyncio.create_task(
            run_subprocess(["sh", "-c", 'sh -c "$1" & wait', "sh", stubborn])
        )
        async with asyncio.timeout(30):
            while not (pidfile.exists() and pidfile.read_text().strip()):
                await asyncio.sleep(0.01)
        guard.stop()
        done = await task
        assert done.returncode == -signal.SIGKILL
        async with asyncio.timeout(30):
            while _alive(int(pidfile.read_text())):
                await asyncio.sleep(0.01)
