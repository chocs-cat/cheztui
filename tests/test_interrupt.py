"""Ctrl-C while `cheztui edit` or `add` writes, and a write with no terminal (DEC-55)."""

import asyncio
import fcntl
import json
import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from cheztui import ops
from cheztui.config import Config
from cheztui.edit import parse_spec
from cheztui.runner import Guard
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import FakeWrite, subcommand
from tests.test_script_cli import spec_file
from tests.test_script_ops import setup_age, setup_file

WAITING = "cheztui: waiting for the write to finish; Ctrl-C again stops it part-way\n"

# cheztui with Ctrl-C as a terminal's command has it: pytest itself may ignore it.
_CHEZTUI = """
import signal, sys
signal.signal(signal.SIGINT, signal.default_int_handler)
from cheztui.cli import main
sys.exit(main(sys.argv[1:]))
"""


def until(condition: Callable[[], object]) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


class Command:
    """A cheztui command that leads a session of its own, as if from a terminal."""

    def __init__(
        self,
        s: Scratch,
        *args: object,
        stdin: int = subprocess.DEVNULL,
        stdout: int | None = None,
        terminal: bool = False,
    ) -> None:
        flags = ("--chezmoi-config", s.config, "--source", s.source, "--destination", s.home)
        self._out, self._err = s.root / "stdout", s.root / "stderr"
        with self._out.open("w") as out, self._err.open("w") as err:
            self.process = subprocess.Popen(
                [sys.executable, "-P", "-c", _CHEZTUI, *map(str, (*flags, *args))],
                stdin=stdin,
                stdout=out if stdout is None else stdout,
                stderr=err,
                start_new_session=True,
                preexec_fn=(lambda: fcntl.ioctl(stdin, termios.TIOCSCTTY, 0)) if terminal else None,
            )

    @property
    def out(self) -> str:
        return self._out.read_text()

    @property
    def err(self) -> str:
        return self._err.read_text()

    def ctrl_c(self) -> None:
        """What a terminal does: SIGINT to the whole process group."""
        os.killpg(self.process.pid, signal.SIGINT)


def write_args(s: Scratch, command: str) -> tuple[object, ...]:
    """An edit of ~/.foo or an add of ~/new, with chezmoi auto-committing."""
    target = setup_file(s)
    s.set_auto_commit(True)
    if command == "edit":
        return ("edit", target, "--ops", spec_file(s))
    (s.home / "new").write_text("new\n")
    return ("add", s.home / "new")


def hook(path: Path, body: str) -> Path:
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


class Held:
    """A hook that waits: `pid` once it runs, until `go`."""

    def __init__(self, s: Scratch, path: Path) -> None:
        self._pid, self.go = s.root / "hook-pid", s.root / "go"
        hook(
            path,
            f'echo $$ > "{self._pid}.new"; mv "{self._pid}.new" "{self._pid}"\n'
            f'while [ ! -e "{self.go}" ]; do sleep 0.02; done',
        )

    @property
    def pid(self) -> int | None:
        return int(self._pid.read_text()) if self._pid.exists() else None

    @property
    def alive(self) -> bool:
        assert self.pid is not None
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        return True


@pytest.fixture
def committing(scratch: Scratch) -> Iterator[Held]:
    """A git hook that holds the write's commit."""
    held = Held(scratch, scratch.source / ".git" / "hooks" / "pre-commit")
    held.go.touch()  # for the setup's own commits
    yield held
    held.go.touch()


def start(s: Scratch, held: Held, *args: object) -> Command:
    held.go.unlink()
    held._pid.unlink(missing_ok=True)
    command = Command(s, *args)
    until(lambda: held.pid is not None or command.process.poll() is not None)
    assert command.process.poll() is None, command.err
    return command


@requires_chezmoi
@pytest.mark.parametrize("command", ["edit", "add"])
def test_the_first_ctrl_c_waits_for_the_write(scratch, committing, command):
    running = start(scratch, committing, *write_args(scratch, command))
    running.ctrl_c()
    until(lambda: running.err == WAITING)
    committing.go.touch()
    assert running.process.wait(60) == 0
    assert running.err == WAITING
    result = "edited ~/.foo → " if command == "edit" else "added ~/new → "
    assert running.out.splitlines()[-1].startswith(result)
    assert scratch.git("status", "--porcelain").stdout == ""
    assert scratch.git("rev-list", "--count", "HEAD").stdout == "2\n"


@requires_chezmoi
@pytest.mark.parametrize("command", ["edit", "add"])
def test_the_second_ctrl_c_stops_the_write_and_says_what_it_left(scratch, committing, command):
    running = start(scratch, committing, *write_args(scratch, command), "--json")
    running.ctrl_c()
    until(lambda: running.err == WAITING)
    running.ctrl_c()
    assert running.process.wait(60) == 1
    assert not committing.alive  # git's hook too, not only chezmoi
    payload = json.loads(running.out)
    source, name = ("dot_foo", "~/.foo") if command == "edit" else ("new", "~/new")
    assert payload["error"] == (
        f"stopped part-way: the source tree has uncommitted changes ({source}), and {name} may "
        "not match its source; check both with chezmoi status and chezmoi git status"
    )
    assert (payload["commit"], payload["verified"]) == (None, False)
    # git removed its lock, so the user can commit or undo what is there.
    scratch.git("add", "-A")


def temp_dir(s: Scratch, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = s.root / "tmp"
    path.mkdir()
    monkeypatch.setenv("TMPDIR", str(path))
    return path


def stop(running: Command) -> dict:
    running.ctrl_c()
    until(lambda: running.err == WAITING)
    running.ctrl_c()
    assert running.process.wait(60) == 1
    return json.loads(running.out)


@requires_chezmoi
@pytest.mark.parametrize("configured", [False, True])  # chezmoi's own `tempDir`
def test_a_stopped_edit_leaves_no_decrypted_contents(scratch, committing, monkeypatch, configured):
    temp = temp_dir(scratch, monkeypatch)
    setup_age(scratch)
    config = scratch.config.read_text().replace("autoCommit = false", "autoCommit = true")
    if configured:
        temp = scratch.root / "configured"
        temp.mkdir()
        config = f"tempDir = {json.dumps(str(temp))}\n{config}"
    scratch.config.write_text(config)
    target = scratch.home / ".foo"
    target.write_text("old\n")
    scratch.run("add", "--encrypt", str(target))
    running = start(scratch, committing, "edit", target, "--ops", spec_file(scratch), "--json")
    (copy,) = temp.glob("chezmoi-encrypted*/.foo")
    assert copy.read_text() == "new\n"
    error = stop(running)["error"]
    assert copy.read_text() == ""  # emptied, and nothing of chezmoi's deleted
    assert "decrypted" not in error
    assert not list((scratch.root / "tmp").glob("cheztui-*"))
    source = scratch.source / "encrypted_dot_foo.age"
    assert scratch.run("decrypt", str(source)).stdout == "new\n"


@requires_chezmoi
def test_a_stop_names_the_decrypted_copy_it_cant_remove(scratch, monkeypatch):
    # gpg works on a copy in a directory that only chezmoi knows.
    temp = temp_dir(scratch, monkeypatch)
    held = Held(scratch, scratch.root / "hold")
    hook(  # encrypts by copying, and waits in the write, not in the preview
        scratch.root / "gpg",
        f"""case "$(ps -o args= -p $PPID)" in *--dry-run*) ;; *) "{scratch.root}/hold" ;; esac
while [ $# -gt 1 ]; do [ "$1" = --output ] && out=$2; shift; done
cp "$1" "$out"
""",
    )
    scratch.config.write_text(
        f'encryption = "gpg"\n[gpg]\ncommand = "{scratch.root}/gpg"\nrecipient = "nobody"\n'
        "[git]\nautoCommit = true\n"
    )
    (scratch.home / "new").write_text("secret\n")
    held.go.touch()
    running = start(scratch, held, "add", scratch.home / "new", "--encrypt", "--json")
    error = stop(running)["error"]
    (copy,) = temp.glob("chezmoi-encryption*")
    assert error.endswith(f"; decrypted contents may be left in {copy}; delete what is there")


@requires_chezmoi
def test_ctrl_c_before_the_write_ends_the_command(scratch):
    args = write_args(scratch, "edit")
    held = Held(scratch, scratch.root / "hook")
    scratch.config.write_text(
        f'[git]\n    autoCommit = true\n[hooks.managed.pre]\n    command = "{scratch.root}/hook"\n'
    )
    held.go.touch()
    running = start(scratch, held, *args)
    running.ctrl_c()
    assert running.process.wait(60) == 130
    held.go.touch()
    assert (running.out, running.err) == ("", "")
    assert scratch.git("status", "--porcelain").stdout == ""


@requires_chezmoi
@pytest.mark.parametrize("prompts_on", ["/dev/tty", "$GPG_TTY"])  # as ssh-keygen does, and gpg
@pytest.mark.parametrize("command", ["edit", "add"])
def test_a_signing_passphrase_that_must_be_typed_fails(scratch, monkeypatch, command, prompts_on):
    args = write_args(scratch, command)
    asks = hook(
        scratch.root / "gpg",
        f'read -r pass < "{prompts_on}" || echo "gpg: no terminal" >&2\nexit 2',
    )
    scratch.git("config", "gpg.program", str(asks))
    scratch.git("config", "commit.gpgsign", "true")
    terminal, tty = pty.openpty()
    try:
        monkeypatch.setenv("GPG_TTY", os.ttyname(tty))
        running = Command(scratch, *args, "--json", stdin=tty, terminal=True)
        try:
            assert running.process.wait(60) == 1
        finally:
            running.process.kill()
    finally:
        os.close(terminal)
        os.close(tty)
    source = "dot_foo" if command == "edit" else "new"
    assert json.loads(running.out)["error"] == (
        "git couldn't sign the commit; if the signing key needs a passphrase, unlock it in its "
        "agent first, since cheztui can't ask for it; the source tree has uncommitted changes "
        f"({source})"
    )


# --- Around the write (#153) --------------------------------------------------------


class Unread:
    """A result bigger than a pipe holds, on one that nobody reads yet, printed after
    a write that has committed."""

    def __init__(self, s: Scratch, command: str) -> None:
        setup_file(s)
        s.set_auto_commit(True)
        text = "".join(f"line {i}\n" for i in range(60_000))
        if command == "edit":
            ops = [{"op": "append", "text": text}]
            (s.root / "ops.json").write_text(json.dumps(ops))
            args: tuple[object, ...] = ("edit", s.home / ".foo", "--ops", s.root / "ops.json")
        else:
            (s.home / "new").write_text(text)
            args = ("add", s.home / "new")
        self.read, write = os.pipe()
        self.running = Command(s, *args, "--json", stdout=write)
        os.close(write)
        # The first bytes: from here on it is printing, and blocked.
        until(lambda: select.select([self.read], [], [], 0)[0] or self.running.process.poll())
        assert self.running.process.poll() is None, self.running.err
        self.sha = s.git("rev-parse", "HEAD").stdout.strip()

    def rest(self) -> bytes:
        with os.fdopen(self.read, "rb") as f:
            return f.read()


PRINTING = "cheztui: printing the result; Ctrl-C again stops that\n"


@requires_chezmoi
@pytest.mark.parametrize("command", ["edit", "add"])
def test_ctrl_c_while_the_result_is_printed_changes_nothing(scratch, command):
    unread = Unread(scratch, command)
    unread.running.ctrl_c()
    until(lambda: unread.running.err == PRINTING)
    payload = json.loads(unread.rest())
    assert unread.running.process.wait(60) == 0
    assert payload["commit"]["sha"] == unread.sha
    assert payload["verified"] is True


@requires_chezmoi
@pytest.mark.parametrize("command", ["edit", "add"])
def test_a_second_ctrl_c_gives_up_on_the_output_and_names_the_commit(scratch, command):
    unread = Unread(scratch, command)
    unread.running.ctrl_c()
    until(lambda: unread.running.err == PRINTING)
    unread.running.ctrl_c()
    assert unread.running.process.wait(60) == 1  # with the pipe still full
    os.close(unread.read)
    done = "edited ~/.foo" if command == "edit" else "added ~/new"
    last = unread.running.err.removeprefix(PRINTING)
    assert last.startswith(f"cheztui: couldn't print the whole result: {done} → {unread.sha[:7]} ")


@requires_chezmoi
def test_a_reader_that_goes_away_still_leaves_the_result_on_stderr(scratch):
    unread = Unread(scratch, "edit")
    os.close(unread.read)
    assert unread.running.process.wait(60) == 1
    expected = f"cheztui: couldn't print the whole result: edited ~/.foo → {unread.sha[:7]} "
    assert unread.running.err.startswith(expected)
    assert unread.running.err.count("\n") == 1


@requires_chezmoi
def test_one_ctrl_c_ends_a_command_that_waits_for_its_ops(scratch):
    target = setup_file(scratch)
    read, write = os.pipe()
    running = Command(scratch, "edit", target, "--ops", "-", stdin=read)
    os.close(read)
    try:
        # It takes this once it reads: more than a pipe holds.
        os.write(write, b" " * 60_000)
        os.write(write, b" " * 60_000)
        running.ctrl_c()
        assert running.process.wait(60) == 130  # with its input still open
    finally:
        running.process.kill()
        os.close(write)
    assert (running.out, running.err) == ("", "")


@requires_chezmoi
@pytest.mark.parametrize("command", ["edit", "add"])
def test_killing_cheztui_leaves_the_write_to_finish(scratch, committing, monkeypatch, command):
    monkeypatch.setenv("TMPDIR", str(scratch.root))  # an edit's spec file stays behind
    running = start(scratch, committing, *write_args(scratch, command))
    os.killpg(running.process.pid, signal.SIGTERM)
    assert running.process.wait(60) == -signal.SIGTERM
    committing.go.touch()
    until(lambda: scratch.git("rev-list", "--count", "HEAD").stdout == "2\n")
    until(lambda: scratch.git("status", "--porcelain").stdout == "")


# --- Moments a command can't be held at from outside ------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


class Editing:
    """A scripted edit of ~/.foo over the fakes, with a guard."""

    def __init__(self, home: Path) -> None:
        self.fake = fake = FakeWrite(dest=home, auto_commit=True)
        self.guard = Guard(lambda guard: None)
        entry = {
            ".foo": {
                "absolute": str(home / ".foo"),
                "sourceAbsolute": "/s/dot_foo",
                "sourceRelative": "dot_foo",
            }
        }

        def reply(argv, env):
            words = subcommand(argv) if argv[0] == "chezmoi" else ()
            if words[:1] == ("managed",):
                empty = {"--include=encrypted", "--include=externals"} & set(words)
                return ops.Completed(argv, 0, json.dumps({} if empty else entry).encode(), b"")
            if words[:1] == ("execute-template",):
                return ops.Completed(argv, 0, b"new\n" if self.wrote else b"old\n", b"")
            return None

        fake.reply(reply)
        self.writes = ops.WriteOps(
            fake.chezmoi(), Config(Path("/c")), git_runner=fake.git_runner, guard=self.guard
        )

    @property
    def wrote(self) -> bool:
        return any(call[0] == "edit" for call in self.fake.chezmoi_calls)

    def start(self) -> asyncio.Task:
        spec = parse_spec('[{"op": "replace", "old": "old", "new": "new"}]')
        return asyncio.create_task(self.writes.edit("~/.foo", spec))


async def test_a_stop_during_the_checks_before_the_write_writes_nothing(home):
    editing = Editing(home)
    checks = editing.fake.hold("source-path")
    task = editing.start()
    while ("source-path",) not in editing.fake.chezmoi_calls:
        await asyncio.sleep(0)
    editing.guard.stop()
    checks.set()
    assert await task == ops.Refusal(ops.STOPPED_FIRST)
    assert not editing.wrote


async def test_a_stop_while_verifying_says_the_write_had_finished(home):
    editing = Editing(home)
    editing.fake.hold("verify")
    task = editing.start()
    while not any(call[0] == "verify" for call in editing.fake.chezmoi_calls):
        await asyncio.sleep(0)
    editing.guard.stop()
    result = await task
    assert result.error == "stopped before ~/.foo was verified; the write itself had finished"
    assert result.verified is False


async def test_a_push_that_needs_a_password_reports_the_commit(home):
    editing = Editing(home)

    def push_fails(argv, env):
        if argv[0] != "chezmoi" or subcommand(argv)[0] != "edit":
            return None
        editing.fake.commit("Update .foo")
        stderr = (
            b"fatal: could not read Username for 'https://example.invalid': Device not configured\n"
            b"chezmoi: git: exit status 128\n"
        )
        return ops.Completed(argv, 1, b"", stderr)

    editing.fake.reply(push_fails)
    result = await editing.start()
    assert result.commit is not None
    assert result.pushed is False
    assert result.error.startswith("git couldn't log in to push; ")
    assert result.error.endswith(f"; chezmoi had committed {result.commit.sha[:7]} (not pushed)")
