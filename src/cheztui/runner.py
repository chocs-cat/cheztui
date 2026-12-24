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

    A missing binary raises `FileNotFoundError` for the caller to map.
    Cancelling the awaiting task kills the child and waits for it (DEC-6).
    """
    calls = _calls.get()
    with calls.one() if calls is not None else contextlib.nullcontext():
        return await _run_subprocess(argv, cwd, env, stdin)


async def _run_subprocess(
    argv: Sequence[str],
    cwd: Path | None,
    env: Mapping[str, str] | None,
    stdin: bytes | None,
) -> Completed:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env={**os.environ, **env} if env is not None else None,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await proc.communicate(stdin)
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    assert proc.returncode is not None
    return Completed(tuple(argv), proc.returncode, stdout, stderr)
