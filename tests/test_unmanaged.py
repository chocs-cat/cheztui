"""What chezmoi doesn't manage, and `cheztui unmanaged` (spec §6 Adopt, §7, §9)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from cheztui import ops
from cheztui.chezmoi import ChezmoiError
from cheztui.cli import main
from cheztui.config import AdoptConfig
from cheztui.runner import Completed
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import FakeWrite, subcommand


def listing(fake: FakeWrite, *listed: Path) -> None:
    """Make chezmoi's `unmanaged` print these paths."""

    def reply(argv, env):
        if subcommand(argv)[:1] != ("unmanaged",):
            return None
        return Completed(argv, 0, b"".join(os.fsencode(p) + b"\0" for p in listed), b"")

    fake.reply(reply)


def looked_under(fake: FakeWrite) -> list[tuple[str, ...]]:
    return [c[3:] for c in fake.chezmoi_calls if c[0] == "unmanaged"]


# --- Roots (spec §9; DEC-26) --------------------------------------------------------------


def test_roots_are_under_the_destination_and_exist(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    (tmp_path / "gone").symlink_to("nowhere")  # it is there, whatever it points at

    def roots(*given: str) -> list[str]:
        found = ops.adopt_roots(AdoptConfig(given), tmp_path)
        return [str(p.relative_to(tmp_path)) for p in found]

    assert roots("~/a", "b", str(tmp_path / "a" / ".." / "b"), "~/missing", "~/gone") == [
        "a",
        "b",
        "b",
        "gone",
    ]
    assert roots("~", "~/") == [".", "."]
    for outside in ("/elsewhere", "~/../x", "../x"):
        with pytest.raises(ops.PathError, match=r"adopt\.roots: .* is outside"):
            roots("~/a", outside)


@pytest.mark.parametrize("roots", [(), ("~/missing",)])
async def test_with_no_root_chezmoi_lists_nothing(tmp_path, roots):
    """`chezmoi unmanaged` with no path would list the whole home."""
    fake = FakeWrite(dest=tmp_path)
    assert await ops.unmanaged(fake.chezmoi(), AdoptConfig(roots)) == ()
    assert looked_under(fake) == []


# --- The model ----------------------------------------------------------------------------


async def test_the_model(tmp_path):
    fake = FakeWrite(dest=tmp_path)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "in").write_text("x")
    (tmp_path / "d.txt").write_text("x")
    (tmp_path / "link").symlink_to("d")
    os.mkfifo(tmp_path / "pipe")
    names = ("link", "pipe", "d.txt", "d/in", "d", "vanished", "link/in")
    listing(fake, *(tmp_path / n for n in names))
    found = await ops.unmanaged(fake.chezmoi(), AdoptConfig(("~",)))
    assert [(str(e.target.relative_to(tmp_path)), e.kind) for e in found] == [
        ("d", "dir"),  # and nothing in it again
        ("d.txt", "file"),
        ("link", "symlink"),
        ("link/in", "file"),
        ("pipe", "other"),
    ]


async def test_children_are_asked_about_by_name(tmp_path):
    fake = FakeWrite(dest=tmp_path)
    assert await ops.unmanaged_children(fake.chezmoi(), tmp_path) == ()
    assert looked_under(fake) == []  # an empty directory: nothing to ask about
    for name in ("a", "ignored"):
        (tmp_path / name).write_text("x")
    listing(fake, tmp_path / "a")
    (child,) = await ops.unmanaged_children(fake.chezmoi(), tmp_path)
    assert child == ops.UnmanagedEntry(tmp_path / "a", "file")
    assert [set(c) for c in looked_under(fake)] == [{str(tmp_path / n) for n in ("a", "ignored")}]
    with pytest.raises(ChezmoiError, match=r"can't list .*missing: No such file"):
        await ops.unmanaged_children(fake.chezmoi(), tmp_path / "missing")


# --- Live (real chezmoi, scratch setup) ---------------------------------------------------


@requires_chezmoi
def test_live_unmanaged(scratch: Scratch, capsys):
    h = scratch.home
    config = h / ".config"
    for directory in ("app/sub", "part", "real"):
        (config / directory).mkdir(parents=True)
    for name in ("app/a", "app/skip", "app/sub/b", "part/managed", "part/new", "skip"):
        (config / name).write_text(f"{name}\n")
    (config / "two\nlines").write_text("x\n")
    (config / "linked").symlink_to("real")
    (config / "real" / "r").write_text("r\n")
    (scratch.source / ".chezmoiignore").write_text("**/skip\n")
    scratch.run("add", str(config / "part" / "managed"))
    settings = config / "cheztui" / "config.toml"
    settings.parent.mkdir()

    def run(*args: object) -> tuple[int, str, str]:
        flags = ("--chezmoi-config", scratch.config, "--source", scratch.source)
        code = main([*map(str, flags), "--destination", str(h), "unmanaged", *map(str, args)])
        out, err = capsys.readouterr()
        return code, out, err

    def found(*args: object) -> list[tuple[str, str]]:
        code, out, err = run(*args, "--json")
        assert (code, err) == (0, "")
        listed = json.loads(out)["unmanaged"]
        assert all(set(e) == {"target", "kind"} for e in listed)
        return [(str(Path(e["target"]).relative_to(config)), e["kind"]) for e in listed]

    everything = [
        ("app", "dir"),
        ("cheztui", "dir"),
        ("linked", "symlink"),
        ("part/new", "file"),
        ("real", "dir"),
        ("two\nlines", "file"),
    ]
    assert found() == everything  # the default roots, two of which don't exist
    assert found(config / "app" / "a", config, config / "app") == everything
    assert found(config / "app" / "a") == [("app/a", "file")]
    assert found(config / "skip", config / "part" / "managed") == []
    settings.write_text('[adopt]\nroots = [".config/part", "~/nowhere"]\n')
    assert found() == [("part/new", "file")]
    assert run() == (0, "file  ~/.config/part/new\n", "")
    settings.write_text("[adopt]\nroots = []\n")
    assert run("--json") == (0, '{\n  "unmanaged": []\n}\n', "")
    assert run() == (0, "", "")

    (h / "plain").write_text("x")
    for path, why in (
        (h / "missing", "~/missing doesn't exist"),
        (h / "plain" / "x", "~/plain/x doesn't exist"),
        (scratch.source, f"{scratch.source} is outside ~"),
    ):
        assert run(h / ".config", path, "--json") == (2, "", f"cheztui: {why}\n")
    settings.write_text('[adopt]\nroots = ["/elsewhere"]\n')
    assert run() == (2, "", "cheztui: adopt.roots: /elsewhere is outside ~\n")
    assert found(config / "part") == [("part/new", "file")]  # the roots aren't looked at


@requires_chezmoi
async def test_live_children(scratch: Scratch):
    top = scratch.home / "d"
    (top / "sub").mkdir(parents=True)
    for name in ("a", "skip", "sub/b", "two\nlines"):
        (top / name).write_text("x\n")
    (scratch.source / ".chezmoiignore").write_text("**/skip\n")
    children = await ops.unmanaged_children(scratch.chezmoi(), top)
    assert [(e.target.name, e.kind) for e in children] == [
        ("a", "file"),
        ("sub", "dir"),
        ("two\nlines", "file"),
    ]
