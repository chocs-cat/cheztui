"""The subprocess runner that `chezmoi.py` and `git.py` share (spec §10).

A runner is an async callable taking an argv and returning a `Completed`.
Tests swap in a fake; the default runs the real binary.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Coroutine, Generator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

_T = TypeVar("_T")


@dataclass(frozen=True)
class Completed:
    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes


class Runner(Protocol):
    async def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
    ) -> Completed: ...


@dataclass
class _Calls:
    """The `run_subprocess` calls under way in one `run()`."""

    under_way: dict[asyncio.Future[None], asyncio.Task[Any]] = field(default_factory=dict)
    ended: bool = False

    @contextlib.contextmanager
    def one(self) -> Generator[None]:
        if self.ended:
            raise asyncio.CancelledError
        task = asyncio.current_task()
        assert task is not None
        done = asyncio.get_running_loop().create_future()
        self.under_way[done] = task
        try:
            yield
        finally:
            del self.under_way[done]
            done.set_result(None)

    async def end(self) -> None:
        """Start no more processes; cancel the calls under way and wait for them."""
        self.ended = True
        calls = dict(self.under_way)
        for task in calls.values():
            task.cancel()
        if calls:
            await asyncio.wait(calls)


_calls: ContextVar[_Calls | None] = ContextVar("_calls", default=None)


def run(main: Coroutine[Any, Any, _T]) -> _T:
    """`asyncio.run`, ending the processes `main` leaves behind before the loop closes.

    A failed read leaves the reads beside it running. `asyncio.run` cancels
    every task left, asyncio's own too: up to Python 3.13, cancelling the one
    that connects a starting process's pipes makes the start wait forever (#93).
    """

    async def ending_calls() -> _T:
        calls = _Calls()
        _calls.set(calls)
        try:
            return await main
        finally:
            await calls.end()

    return asyncio.run(ending_calls())


async def run_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin: bytes | None = None,
) -> Completed:
    """Run `argv` with `env` merged over the process environment.

    It is done once the process itself has exited, with the output written by
    then: a helper the process leaves running isn't waited for (#126).
    A missing binary raises `FileNotFoundError` for the caller to map.
    Cancelling the awaiting task kills the child and waits for it (DEC-6).
    """
    calls = _calls.get()
    with calls.one() if calls is not None else contextlib.nullcontext():
        return await _run_subprocess(argv, cwd, env, stdin)


class _Output:
    """A pipe for one of a child's output streams, read until the child has exited.

    It isn't asyncio's own (`subprocess.PIPE`), because asyncio also waits for
    its pipes to close, and a helper the child leaves running holds them open.
    """

    # The most a pipe can hold: Linux's default limit; macOS's is 64 KiB.
    _CAPACITY = 1 << 20

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._data = bytearray()
        self._taken = False
        self._open = True
        self._fd, self.write_fd = os.pipe()
        os.set_blocking(self._fd, False)
        self._loop.add_reader(self._fd, self._read)

    def _read(self) -> int:
        """Read what is there, up to 64 KiB; 0 when there is nothing."""
        if not self._open:
            return 0
        try:
            chunk = os.read(self._fd, 1 << 16)
        except BlockingIOError:
            return 0
        if not chunk:
            self.close()
        elif not self._taken:
            self._data += chunk
        return len(chunk)

    def take(self) -> bytes:
        """Everything written so far, including what is still in the pipe.

        Later output is read and dropped, so a helper that still writes gets
        neither a broken pipe nor a full one while the event loop runs.
        """
        left = self._CAPACITY  # a helper that never stops writing can't hold this up
        while left > 0 and (size := self._read()):
            left -= size
        self._taken = True
        return bytes(self._data)

    def close(self) -> None:
        if self._open:
            self._open = False
            self._loop.remove_reader(self._fd)
            os.close(self._fd)


async def _run_subprocess(
    argv: Sequence[str],
    cwd: Path | None,
    env: Mapping[str, str] | None,
    stdin: bytes | None,
) -> Completed:
    with contextlib.ExitStack() as undo:
        out = _Output()
        undo.callback(out.close)
        undo.callback(os.close, out.write_fd)
        err = _Output()
        undo.callback(err.close)
        undo.callback(os.close, err.write_fd)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env={**os.environ, **env} if env is not None else None,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=out.write_fd,
            stderr=err.write_fd,
        )
        undo.pop_all()
    # The child has its own copies; with these open, the pipes would never end.
    os.close(out.write_fd)
    os.close(err.write_fd)
    try:
        await proc.communicate(stdin)  # feeds stdin, then waits for the exit
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    finally:
        stdout, stderr = out.take(), err.take()
    assert proc.returncode is not None
    return Completed(tuple(argv), proc.returncode, stdout, stderr)
