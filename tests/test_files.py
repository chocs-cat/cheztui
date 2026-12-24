"""The managed list and `cheztui files` (spec §6 Files, §7; DEC-15, DEC-47)."""

from __future__ import annotations

import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from cheztui import ops
from cheztui.chezmoi import DumpEntry, ManagedEntry
from cheztui.cli import main
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_chezmoi import FakeChezmoi

H = Path("/h")
S = Path("/s")


def entry(name: str, source: str | None = None) -> ManagedEntry:
    source = name if source is None else source
    return ManagedEntry(name, H / name, S / source, source)


def listed(*names: str) -> dict[str, ManagedEntry]:
    return {n: entry(n) for n in names}


def dumped(name: str, type: str = "file", perm: int | None = 0o644) -> DumpEntry:
    return DumpEntry(name, type, perm, "", None, None)


def test_the_model_on_canned_metadata():
    row = ops.DriftRow(H / "a.b", S / "a.b", "you", "re-add", "MM", ("exec",), "file", False)
    managed = listed("d", "d/run", "d/empty", "ext", "holder", "key", "link", "s.sh", "a.b")
    managed["gone"] = entry("gone", "")  # a `.chezmoiremove` target: no relative source
    files = ops.build_files(
        ops.Drift((row,)),
        managed,
        listed("d/empty"),
        listed("key"),
        listed("ext"),
        {n: m for n, m in managed.items() if n not in ("ext", "holder")},
        {
            "remove": listed("gone"),
            "script": listed("s.sh"),
            "dir": listed("d", "holder"),
            "symlink": listed("link"),
        },
        {
            "d": dumped("d", "dir", 0o755),
            "d/run": dumped("d/run", perm=0o755),
            "link": dumped("link", "symlink", None),
        },
    )
    assert [(e.relative, e.kind, e.tags, e.drift, e.source is not None) for e in files] == [
        ("a.b", "file", ("exec",), "you", True),
        ("d", "dir", ("dir",), None, True),
        ("d/empty", "file", ("tmpl",), None, True),  # renders to nothing: not in `dump`
        ("d/run", "file", ("exec",), None, True),
        ("ext", "file", ("ext",), None, False),
        ("gone", "remove", (), None, False),
        ("holder", "dir", (), None, False),
        ("key", "file", ("enc",), None, True),
        ("link", "symlink", ("link",), None, True),
        ("s.sh", "script", (), None, True),
    ]
    assert files[0].row is row


async def test_one_refresh_runs_each_managed_call_once(tmp_path):
    fake = FakeChezmoi.drifted(tmp_path)
    chezmoi = ops.sharing(fake.chezmoi())
    drift = await ops.drift(chezmoi)

    async def done() -> ops.Drift:
        return drift

    await ops.files(chezmoi, done())
    managed = [c for c in fake.chezmoi_calls if c[0] == "managed"]
    assert len(managed) == len(set(managed))
    assert [c for c in fake.chezmoi_calls if c[0] == "status"] == [
        ("status", "--path-style=absolute")
    ]


def make_live(s: Scratch) -> None:
    """A source and home with every kind of entry, and each way to have no source."""
    h = s.home
    (s.root / "extfile").write_text("external\n")
    (s.root / "pack").mkdir()
    (s.root / "pack" / "lib").write_text("lib\n")
    with tarfile.open(s.root / "pack.tgz", "w:gz") as tar:
        tar.add(s.root / "pack", "pack")
    repo = s.root / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "inside").write_text("inside\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "repo"], check=True)
    (s.source / ".chezmoiexternal.toml").write_text(
        "".join(
            f'["{target}"]\n    type = "{kind}"\n    url = "file://{s.root / url}"\n{extra}'
            for target, kind, url, extra in (
                (".vendor/tool", "file", "extfile", ""),
                (".arch", "archive", "pack.tgz", "    stripComponents = 1\n"),
                (".repo", "git-repo", "repo", ""),
            )
        )
    )
    (s.source / "dot_arch").mkdir()
    (s.source / "dot_arch" / "mine").write_text("mine\n")
    (s.source / "dot_dir").mkdir()
    (s.source / "dot_dir" / "plain").write_text("plain\n")
    (s.source / "executable_dot_tool").write_text("#!/bin/sh\n")
    (s.source / "symlink_dot_link").write_text(".dir/plain\n")
    (s.source / "dot_nothing.tmpl").write_text("{{ if false }}x{{ end }}")
    (s.source / "run_once_hello.sh").write_text("#!/bin/sh\n:\n")
    (s.source / ".chezmoiremove").write_text(".old\n")
    s.run("apply", "--force")
    s.commit_all("initial")
    (h / ".old").write_text("old\n")
    (h / ".vendor" / "tool").write_text("changed\n")


@requires_chezmoi
def test_live_files_and_status_json(scratch: Scratch, capsys):
    make_live(scratch)
    h, src = scratch.home, scratch.source
    flags = [
        "--chezmoi-config",
        str(scratch.config),
        "--source",
        str(src),
        "--destination",
        str(h),
    ]
    assert main([*flags, "files", "--json"]) == 0
    files = json.loads(capsys.readouterr().out)["files"]
    assert [set(f) for f in files] == [{"target", "source", "kind", "tags", "drift"}] * len(files)
    assert [f["target"] for f in files] == sorted(f["target"] for f in files)
    found = {
        str(Path(f["target"]).relative_to(h)): (
            None if f["source"] is None else str(Path(f["source"]).relative_to(src)),
            f["kind"],
            f["tags"],
            f["drift"],
        )
        for f in files
    }
    assert found == {
        ".arch": (None, "dir", ["ext", "dir"], None),
        ".arch/lib": (None, "file", ["ext"], None),
        ".arch/mine": ("dot_arch/mine", "file", [], None),
        ".dir": ("dot_dir", "dir", ["dir"], None),
        ".dir/plain": ("dot_dir/plain", "file", [], None),
        ".link": ("symlink_dot_link", "symlink", ["link"], None),
        ".nothing": ("dot_nothing.tmpl", "file", ["tmpl"], None),
        ".old": (None, "remove", [], "src"),
        ".repo": (None, "dir", ["ext"], None),  # one entry: chezmoi leaves its files to git
        ".tool": ("executable_dot_tool", "file", ["exec"], None),
        ".vendor": (None, "dir", ["dir"], None),
        ".vendor/tool": (None, "file", ["ext"], "you"),
        "hello.sh": ("run_once_hello.sh", "script", [], None),
    }

    assert main([*flags, "status", "--json"]) == 0
    rows = {r["target"]: r for r in json.loads(capsys.readouterr().out)["rows"]}
    tool = rows[str(h / ".vendor" / "tool")]
    assert (tool["source"], tool["direction"], tool["tags"]) == (None, "you", ["ext"])

    assert main([*flags, "files"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(files)
    assert [line.split() for line in lines if ".tool" in line or "/tool" in line] == [
        ["file", "~/.tool", "exec"],
        ["you→", "file", "~/.vendor/tool", "ext"],
    ]


@requires_chezmoi
def test_live_files_of_an_empty_setup(scratch: Scratch, capsys):
    flags = ["--chezmoi-config", str(scratch.config), "--source", str(scratch.source)]
    flags += ["--destination", str(scratch.home)]
    assert main([*flags, "files", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"files": []}
    assert main([*flags, "files"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("kind", "tags", "sourced", "takes"),
    [
        ("file", (), True, {"forget", "edit", "edit-source"}),
        ("file", ("tmpl",), True, {"forget", "edit", "edit-source"}),
        ("symlink", ("link",), True, {"forget", "edit", "edit-source"}),
        ("dir", ("dir",), True, {"forget"}),
        ("script", (), True, {"forget"}),
        ("file", ("ext",), False, set()),
        ("dir", ("dir",), False, set()),
    ],
    ids=["file", "template", "symlink", "dir", "script", "external", "holder"],
)
def test_what_an_entry_in_sync_takes(kind, tags, sourced, takes):
    """Nothing to apply, re-add or merge (DEC-48); the rest follows the entry."""
    item = ops.FileEntry(H / "x", "x", S / "x" if sourced else None, kind, tags)
    actions: tuple[ops.Action, ...] = ("forget", "edit", "edit-source")
    assert {a for a in actions if ops.eligibility(a, item) is None} == takes
    for action in ("apply", "re-add", "merge"):
        assert ops.eligibility(action, item) == "in sync"


def test_a_drifted_entry_is_judged_as_its_drift_row(tmp_path):
    row = ops.DriftRow(
        tmp_path / "x", S / "x", "src", "apply", " M", ("tmpl",), "file", fix_overwrites=False
    )
    (tmp_path / "x").write_text("x\n")
    item = ops.FileEntry(tmp_path / "x", "x", S / "x", "file", ("tmpl",), row)
    for action in ("apply", "re-add", "merge", "forget", "edit", "edit-source"):
        assert ops.eligibility(action, item) == ops.eligibility(action, row)
    assert ops.eligibility("re-add", item) == "a template"
