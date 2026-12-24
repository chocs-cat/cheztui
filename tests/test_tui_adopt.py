"""The Adopt view: its reads, tree, detail and keys (spec §6 Adopt; DEC-48, DEC-52)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from textual.content import Content
from textual.pilot import Pilot

from cheztui import ops
from cheztui.chezmoi import ChezmoiError
from cheztui.config import AdoptConfig, Config, SecretsConfig, UiConfig
from cheztui.ops import AddChoice, AddFlag, Preflight, UnmanagedEntry, WriteEntry, WritePlan
from cheztui.secrets import MASK
from cheztui.tui.app import CheztuiApp
from cheztui.tui.views.adopt import AdoptView
from cheztui.tui.views.base import RowList
from cheztui.tui.views.drift import DriftView
from cheztui.tui.widgets.picker import FlagPicker
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_chezmoi import FakeChezmoi
from tests.fake_write import H, S
from tests.test_tui import TOKEN, make_app, text
from tests.test_tui_actions import live_app, log_line, logged, settled, until, until_modal, writes
from tests.test_tui_confirm import snapshot_root  # noqa: F401 (a fixture)
from tests.test_tui_files import files, key_bar, root  # noqa: F401 (a fixture)


def with_unmanaged(at: Path, **kwargs) -> FakeChezmoi:
    """`.config/app` wholly unmanaged, with an ignored child; and one of each kind beside it."""
    config = at / "home" / ".config"
    (config / "app" / "sub").mkdir(parents=True)
    (config / "app" / "sub" / "deep").write_text("deep\n")
    (config / "app" / "skip").write_text("x\n")
    (config / "app" / "main.toml").write_text("plain\n")
    (config / "lib").mkdir()
    (config / "lib" / "token").write_text(f"plain\ntoken = {TOKEN}\n")
    (config / "link").symlink_to("app")
    os.mkfifo(config / "pipe")
    return FakeChezmoi.drifted(
        at,
        unmanaged={config / n for n in ("app", "lib/token", "link", "pipe")},
        ignored={config / "app" / "skip"},
        **kwargs,
    )


def adopt(app: CheztuiApp) -> AdoptView:
    return app.query_one(AdoptView)


def lines(app: CheztuiApp) -> list[str]:
    listing = adopt(app).query_one(RowList)
    prompts = [listing.get_option_at_index(i).prompt for i in range(listing.option_count)]
    return [str(p.plain if isinstance(p, Content) else p)[2:] for p in prompts]


def names(app: CheztuiApp) -> list[str]:
    return [n.target.name for n in adopt(app).shown]


async def go_to(pilot: Pilot, name: str) -> None:
    app = pilot.app
    assert isinstance(app, CheztuiApp)
    await pilot.press(*["k"] * len(names(app)), *["j"] * names(app).index(name))


async def open_adopt(pilot: Pilot, name: str | None = None) -> None:
    await settled(pilot)
    await pilot.press("6")
    await settled(pilot)
    if name is not None:
        await go_to(pilot, name)
        await settled(pilot)


def scans(fake: FakeChezmoi) -> int:
    """The scans of the roots, so not what is asked about an opened directory's children."""
    config = str(fake.dest / ".config")
    return sum(1 for c in fake.chezmoi_calls if c[:1] == ("unmanaged",) and config in c)


TREE = [
    "▾ .config",
    "  ▸ app",
    "  ▾ lib",
    "      token",
    "    link  link",
    "    pipe  can't be added",
]


# --- Reads ---------------------------------------------------------------------------------


async def test_it_reads_only_while_it_shows(tmp_path, root):  # noqa: F811
    fake = with_unmanaged(root)
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("g")
        await settled(pilot)
        assert (scans(fake), adopt(app).rows) == (0, None)
        await pilot.press("6")
        await settled(pilot)
        assert (scans(fake), lines(app)) == (1, TREE)
        assert text(app, "#tabs").strip().endswith("6 Adopt")
        await pilot.press("g")
        await settled(pilot)
        assert scans(fake) == 2
        await pilot.press("1", "6")
        await settled(pilot)
        assert scans(fake) == 2  # nothing has changed since
        await pilot.press("1", "g")
        await settled(pilot)
        assert scans(fake) == 2
        fake.unmanaged.discard(root / "home" / ".config" / "link")
        await pilot.press("6")
        await settled(pilot)
        assert scans(fake) == 3
        assert "link" not in names(app)
        # The roots changed in the config file.
        app.settings = Config(app.settings.path, adopt=AdoptConfig(roots=("~/.config/lib",)))
        app.apply_settings()
        await settled(pilot)
        assert names(app) == [".config", "lib", "token"]


async def test_a_failure_stays_in_adopt(tmp_path, root):  # noqa: F811
    fake = with_unmanaged(root)
    fake.fail("unmanaged", f"chezmoi: token = {TOKEN}\n".encode())
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await open_adopt(pilot)
        message = text(app, "#adopt #list-message")
        assert message.startswith("✗ ")
        assert TOKEN not in message + repr(app.session_log)
        assert MASK in repr(app.session_log)
        assert app.query_one(DriftView).rows
        assert files(app).rows
        assert log_line(app) == ""
        app.settings = Config(app.settings.path, adopt=AdoptConfig(roots=("/elsewhere",)))
        app.apply_settings()
        await settled(pilot)
        assert "adopt.roots: " in text(app, "#adopt #list-message")


async def test_a_slow_scan_delays_nothing_and_esc_stops_it(tmp_path, root):  # noqa: F811
    fake = with_unmanaged(root)
    release = fake.hold("unmanaged")
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("6")
        assert log_line(app) == "looking for what isn't managed…"
        await pilot.press("g")
        await until(pilot, lambda: not app.reading)
        assert app.query_one(DriftView).rows
        assert app.looking
        await pilot.press("escape")
        assert (app.looking, log_line(app)) == (False, "refresh cancelled")
        release.set()
        await settled(pilot)
        assert adopt(app).rows is None
        await pilot.press("1", "6")  # shown again: it was never read
        await settled(pilot)
        assert lines(app) == TREE


# --- The tree -------------------------------------------------------------------------------


async def test_opening_a_directory_lists_what_is_in_it(tmp_path, root):  # noqa: F811
    app = make_app(with_unmanaged(root), tmp_path)
    app_dir = root / "home" / ".config" / "app"
    async with app.run_test() as pilot:
        await open_adopt(pilot, "app")
        await pilot.press("right")
        await settled(pilot)
        assert lines(app)[1:4] == ["  ▾ app", "      main.toml", "    ▸ sub"]  # no `skip`
        await go_to(pilot, "sub")
        await pilot.press("right")
        await settled(pilot)
        assert "deep" in names(app)
        await go_to(pilot, "deep")
        await pilot.press("space")
        # A refresh reads the open directories again, and keeps the selection.
        (app_dir / "new").write_text("x\n")
        await pilot.press("g")
        await settled(pilot)
        assert names(app)[1:6] == ["app", "main.toml", "new", "sub", "deep"]
        assert adopt(app).selected == {app_dir / "sub" / "deep"}
        await go_to(pilot, "app")
        await pilot.press("left")
        assert lines(app) == TREE
        await go_to(pilot, "link")  # a symlink to a directory isn't one
        await pilot.press("right")
        assert lines(app) == TREE
        await go_to(pilot, "lib")
        await pilot.press("left")
        assert "token" not in names(app)


async def test_a_refresh_during_a_directorys_read_replaces_it(tmp_path, root):  # noqa: F811
    fake = with_unmanaged(root)
    app = make_app(fake, tmp_path)
    app_dir = root / "home" / ".config" / "app"
    async with app.run_test() as pilot:
        await open_adopt(pilot, "app")
        release = fake.hold("unmanaged")
        await pilot.press("right")
        assert lines(app)[1] == "  ▾ app  reading…"
        await pilot.press("g")
        (app_dir / "main.toml").unlink()
        (app_dir / "other").write_text("x\n")
        release.set()
        await settled(pilot)
        assert names(app)[1:4] == ["app", "other", "sub"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
async def test_a_directory_that_cant_be_read_fails_alone(tmp_path, root):  # noqa: F811
    app = make_app(with_unmanaged(root), tmp_path)
    app_dir = root / "home" / ".config" / "app"
    app_dir.chmod(0)
    try:
        async with app.run_test() as pilot:
            await open_adopt(pilot, "app")
            await pilot.press("right")
            await settled(pilot)
            assert "Permission denied" in lines(app)[1]
            await pilot.press("g")
            await settled(pilot)
            assert "Permission denied" in lines(app)[1]
            assert lines(app)[2:] == TREE[2:]
            assert sum("Permission denied" in entry for entry in logged(app)) == 2
            app_dir.chmod(0o755)
            await pilot.press("left", "right")  # opened again, it tries again
            await settled(pilot)
            assert "main.toml" in names(app)
    finally:
        app_dir.chmod(0o755)


# --- The detail ------------------------------------------------------------------------------


async def test_the_detail_is_masked_until_revealed(tmp_path, root):  # noqa: F811
    app = make_app(with_unmanaged(root), tmp_path)
    async with app.run_test() as pilot:
        await open_adopt(pilot, "token")
        assert "size  " in text(app, "#adopt #detail-head")
        body = text(app, "#adopt #detail-body")
        assert (TOKEN in body, MASK in body, "plain" in body) == (False, True, True)
        await pilot.press("R")
        await settled(pilot)
        assert TOKEN in text(app, "#adopt #detail-body")
        await go_to(pilot, "pipe")
        await settled(pilot)
        assert "can't add it" in text(app, "#adopt #detail-body")
        await go_to(pilot, "link")
        await settled(pilot)
        assert "to    app" in text(app, "#adopt #detail-head")


async def test_reading_a_body_never_waits_or_follows(tmp_path):
    async def read(name: str, **secrets) -> str:
        entry = UnmanagedEntry(tmp_path / name, "file")  # what it was when it was listed
        return (await ops.unmanaged_body(SecretsConfig(**secrets), entry, tmp_path)).text

    (tmp_path / "file").write_text("text\n")
    (tmp_path / "binary").write_bytes(b"a\0b")
    (tmp_path / "big").write_bytes(b"x" * (ops.BODY_LIMIT + 1))
    (tmp_path / "link").symlink_to("file")
    os.mkfifo(tmp_path / "pipe")
    assert await read("file") == "text\n"
    assert "text" not in await read("file", always_mask=("**/file",))
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "file").write_text("text\n")
    (tmp_path / "way").symlink_to("real")
    assert "text" not in await read("way/file", always_mask=("~/real/*",))
    assert await read("binary") == "(binary, 3 bytes)"
    assert await read("big") == f"({ops.BODY_LIMIT + 1} bytes: too big to show)"
    for name, why in (("pipe", "isn't a regular file"), ("link", "can't read"), ("no", "No such")):
        with pytest.raises(ChezmoiError, match=why):
            await read(name)


# --- Keys ------------------------------------------------------------------------------------


async def test_which_keys_work(tmp_path, root):  # noqa: F811
    app = make_app(with_unmanaged(root), tmp_path)
    async with app.run_test() as pilot:
        await open_adopt(pilot, "app")
        assert "a Add  i Ignore  ←/→ Open" in key_bar(app)
        await go_to(pilot, "pipe")
        assert "Add" not in key_bar(app)
        assert "i Ignore" in key_bar(app)
        await go_to(pilot, "lib")  # only the way to `token`
        assert "Add" not in key_bar(app)
        assert "Ignore" not in key_bar(app)
        await pilot.press("space")
        assert adopt(app).selected == set()


async def until_flags(pilot: Pilot) -> FlagPicker:
    await until(
        pilot, lambda: isinstance(pilot.app.screen, FlagPicker) and pilot.app.screen.is_mounted
    )
    screen = pilot.app.screen
    assert isinstance(screen, FlagPicker)
    return screen


def choice(*offered: AddFlag, needs_follow: bool = False) -> AddChoice:
    entry = WriteEntry(H / ".a", None, "add", True)
    return AddChoice(WritePlan(Preflight(S, H, S, False, ()), (entry,)), offered, needs_follow)


LINK = choice("template", "create", "follow", needs_follow=True)
PICKS: tuple[tuple[AddChoice, list[str], set[AddFlag]], ...] = (
    (choice("template", "create"), [], set()),
    (choice("template", "create"), ["j", "space"], {"create"}),
    (choice("template", "create"), ["space", "space"], set()),
    (LINK, ["space"], {"template", "follow"}),
    (LINK, ["space", "j", "j", "space"], set()),
    (LINK, ["j", "j", "space"], {"follow"}),
)


async def test_picking_flags(tmp_path):
    app = make_app(FakeChezmoi.in_sync(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        for found, keys, flags in PICKS:
            results: list[frozenset[AddFlag] | None] = []
            await app.push_screen(FlagPicker(found), results.append)
            await pilot.press(*keys, "enter")
            await pilot.pause()
            assert results == [flags], keys


async def test_leaving_the_picker_or_the_preview_adds_nothing(tmp_path, root):  # noqa: F811
    fake = with_unmanaged(root)
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await open_adopt(pilot, "token")
        await pilot.press("a")
        await until_flags(pilot)
        await pilot.press("escape")
        await settled(pilot)
        assert log_line(app) == "nothing added"
        await pilot.press("i")
        await until_modal(pilot)
        await pilot.press("escape")
        await settled(pilot)
        assert log_line(app) == "preview cancelled"
        assert writes(fake) == []


# --- Live ------------------------------------------------------------------------------------


@requires_chezmoi
async def test_live_add_then_ignore(scratch: Scratch, monkeypatch):
    monkeypatch.setenv("HOME", str(scratch.home))
    app = live_app(scratch)
    config = scratch.home / ".config"
    (config / "app").mkdir(parents=True)
    for name in ("app/a", "app/b", "noise"):
        (config / name).write_text(f"{name}\n")
    async with app.run_test() as pilot:
        await open_adopt(pilot)
        assert names(app) == [".config"]  # nothing in it is managed yet
        for name in (".config", "app"):
            await go_to(pilot, name)
            await pilot.press("right")
            await settled(pilot)
        await go_to(pilot, "a")
        await pilot.press("a")
        await until_flags(pilot)
        await pilot.press("space", "enter")
        modal = await until_modal(pilot)
        assert "+app/a" in str(modal.query_one("#preview-diff").render())
        await pilot.press("enter")
        await settled(pilot)
        assert log_line(app).startswith("added ")
        assert (scratch.source / "dot_config" / "app" / "a.tmpl").exists()
        assert names(app) == [".config", "app", "b", "noise"]
        assert config / "app" / "a" in {n.target for n in files(app).rows or ()}

        await go_to(pilot, "noise")
        await pilot.press("i")
        await until_modal(pilot)
        await pilot.press("enter")
        await settled(pilot)
        assert log_line(app).startswith("ignored ")
        assert names(app) == [".config", "app", "b"]
        assert (scratch.source / ".chezmoiignore").read_text() == ".config/noise\n"
        assert (config / "noise").exists()
        assert scratch.git("status", "--porcelain").stdout == ""


def test_snapshot_adopt(snap_compare, snapshot_root):  # noqa: F811
    fake = with_unmanaged(snapshot_root, upstream=set())
    (snapshot_root / "home" / ".config" / "lib" / "token").chmod(0o644)
    config = Config(snapshot_root / "config.toml", ui=UiConfig())
    app = CheztuiApp(config, fake.chezmoi(), git_runner=fake.git_runner)

    async def opened(pilot: Pilot) -> None:
        await open_adopt(pilot, "app")
        await pilot.press("right")
        await settled(pilot)
        await go_to(pilot, "token")
        await settled(pilot)

    assert snap_compare(app, terminal_size=(120, 32), run_before=opened)
