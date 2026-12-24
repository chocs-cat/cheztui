"""The Files view: switching, the tree, its filter and selection, and its reads
(spec §4 List, §6 Files; DEC-20, DEC-42, DEC-48)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from textual.content import Content

from cheztui.tui.app import CheztuiApp
from cheztui.tui.screens import HelpScreen
from cheztui.tui.views.base import FilterInput, RowList
from cheztui.tui.views.drift import DriftView
from cheztui.tui.views.files import FilesView
from tests.fake_chezmoi import FakeChezmoi
from tests.test_chezmoi_reads import HOME, ROOT
from tests.test_tui import make_app, settled, text
from tests.test_tui_screens import screen_text
from tests.watching import eventually

# `.dir/inner` drifted, so there is drift inside a directory.
INNER = f"MM {HOME}/.dir/inner\n"


@pytest.fixture(autouse=True)
def home(monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(HOME))
    return HOME


def fake_with_inner(**kwargs) -> FakeChezmoi:
    fake = FakeChezmoi.drifted(**kwargs)
    fake.status += INNER
    return fake


def files(app: CheztuiApp) -> FilesView:
    return app.query_one(FilesView)


def lines(app: CheztuiApp) -> list[str]:
    """The Files list as shown, without the gutter."""
    listing = files(app).query_one(RowList)
    prompts = [listing.get_option_at_index(i).prompt for i in range(listing.option_count)]
    assert all(isinstance(p, Content) for p in prompts)
    return [str(getattr(p, "plain", p))[2:] for p in prompts]


def names(app: CheztuiApp) -> list[str]:
    return [n.target.name for n in files(app).shown]


def current(app: CheztuiApp) -> str:
    row = files(app).current()
    assert row is not None
    return row.target.name


def targets(app: CheztuiApp) -> list[str]:
    return [n.target.name for n in files(app).targets()]


def key_bar(app: CheztuiApp) -> str:
    return text(app, "#key-bar")


async def go_to(pilot, name: str) -> None:
    app = pilot.app
    step = names(app).index(name) - (files(app).query_one(RowList).highlighted or 0)
    await pilot.press(*(["j"] if step > 0 else ["k"]) * abs(step))


TOP = [".both file", ".dir", ".gone", ".link", ".mine", ".tmplfile", ".tool", "hello.sh"]


# --- Switching (spec §4, §5 Keys; DEC-20) ----------------------------------------------


async def test_one_and_two_switch_views_and_the_frame_follows(tmp_path):
    app = make_app(FakeChezmoi.drifted(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        assert app.view is app.query_one(DriftView)  # it opens on Drift (DEC-1)
        assert not files(app).display
        drift_keys = key_bar(app)
        await pilot.press("2")
        assert app.view is files(app)
        assert files(app).display
        assert not app.query_one(DriftView).display
        assert files(app).query_one(RowList).has_focus
        assert key_bar(app) != drift_keys
        assert "Open" not in key_bar(app)  # the cursor is on a file
        await pilot.press("question_mark")
        assert isinstance(app.screen, HelpScreen)
        assert screen_text(app).startswith("Files\n←/→")
        await pilot.press("escape", "1")
        assert app.view is app.query_one(DriftView)
        assert key_bar(app) == drift_keys


# --- The tree (spec §6 Files Rows) ------------------------------------------------------


async def test_the_tree_opens_closed_and_marks_what_is_inside(tmp_path):
    app = make_app(fake_with_inner(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        assert names(app) == TOP
        assert "▸ .dir  drifted inside" in lines(app)
        assert "  .mine  you→ MM" in lines(app)
        assert "  .tool  src→  M  exec" in lines(app)
        assert "  .link" in lines(app)  # in sync: the name alone
        await go_to(pilot, ".dir")
        assert "Open" in key_bar(app)
        await pilot.press("right")
        assert names(app) == [*TOP[:2], "inner", *TOP[2:]]
        assert "▾ .dir" in lines(app)
        assert "    inner  you→ MM" in lines(app)
        assert "Close" in key_bar(app)
        await pilot.press("j", "left")  # from a child, up to its directory
        assert current(app) == ".dir"
        await pilot.press("left")
        assert names(app) == TOP


async def test_a_directory_above_an_entry_is_listed_and_takes_no_selection(tmp_path):
    fake = FakeChezmoi.in_sync(source=ROOT / "source", dest=HOME)
    fake.managed[None] = (
        f'{{".chezmoiscripts/t.sh": {{"absolute": "{HOME}/.chezmoiscripts/t.sh",'
        f' "sourceAbsolute": "{ROOT}/source/t", "sourceRelative": "t"}}}}'
    )
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2", "space")
        assert lines(app) == ["▸ .chezmoiscripts"]
        assert (files(app).selected, targets(app)) == (set(), [])
        await pilot.press("right", "j", "space")
        assert targets(app) == ["t.sh"]


async def test_a_remove_target_is_marked(tmp_path):
    fake = FakeChezmoi.in_sync(source=ROOT / "source", dest=HOME)
    entry = (
        f'{{".old": {{"absolute": "{HOME}/.old", "sourceAbsolute": "{ROOT}/source",'
        ' "sourceRelative": ""}}'
    )
    fake.managed.update({None: entry, "remove": entry})
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        assert lines(app) == ["  .old  removed by a rule"]


async def test_nothing_managed_says_so(tmp_path):
    app = make_app(FakeChezmoi.in_sync(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        assert text(app, "#files #list-message") == "nothing is managed"


# --- Filter and selection (spec §4 List; DEC-48) ----------------------------------------


async def test_a_filter_finds_a_file_in_a_collapsed_directory(tmp_path):
    app = make_app(fake_with_inner(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2", "slash", *"inner")
        assert names(app) == [".dir", "inner"]
        assert "▾ .dir" in lines(app)
        await pilot.press("enter", "j")
        assert current(app) == "inner"
        await pilot.press("slash", "escape")
        assert names(app) == TOP
        assert current(app) == ".dir"  # the closest row still on screen


async def test_selection_and_open_directories_survive_and_hidden_rows_are_left_alone(tmp_path):
    app = make_app(FakeChezmoi.drifted(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".dir")
        await pilot.press("right", "j", "space")
        await go_to(pilot, ".mine")
        await pilot.press("space")
        assert targets(app) == ["inner", ".mine"]

        await pilot.press("slash", *"mine", "enter")  # filtered out
        assert targets(app) == [".mine"]
        await pilot.press("slash", "escape", "1", "2", "g")
        await settled(pilot)
        assert targets(app) == ["inner", ".mine"]
        assert "inner" in names(app)

        await go_to(pilot, ".dir")
        await pilot.press("left")  # collapsed: selected, not on screen
        assert targets(app) == [".mine"]
        await go_to(pilot, ".mine")
        await pilot.press("space")
        await go_to(pilot, ".tool")
        assert targets(app) == [".tool"]  # nothing shown is selected: the current row
        await go_to(pilot, ".dir")
        await pilot.press("right")
        assert targets(app) == ["inner"]


async def test_a_selected_directory_shown_only_for_a_match_is_not_taken(tmp_path):
    app = make_app(FakeChezmoi.drifted(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".dir")
        await pilot.press("space", "slash", *"inner", "enter", "j")
        assert targets(app) == ["inner"]
        assert not app.query_one("#files", FilesView).query_one(FilterInput).has_focus


# --- Reads with either view showing (spec §5 Reads in the TUI; DEC-6, DEC-33) -----------


async def test_a_read_fills_the_view_that_is_not_showing(tmp_path):
    fake = FakeChezmoi.drifted()
    release = fake.hold("status")
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("2")
        release.set()
        await settled(pilot)
        assert names(app) == TOP
        assert len(app.query_one(DriftView).shown) == 6


async def test_drift_does_not_wait_for_the_files_reads(tmp_path):
    fake = FakeChezmoi.drifted()
    release = asyncio.Event()

    async def runner(argv, **kwargs):
        if list(argv[1:]) == ["--no-tty", "dump", "--format=json"]:  # Files' own, of everything
            await release.wait()
        return await fake.chezmoi_runner(argv, **kwargs)

    app = make_app(fake, tmp_path)
    app.chezmoi.runner = runner
    async with app.run_test() as pilot:
        drift = app.query_one(DriftView)
        await eventually(lambda: drift.rows is not None)
        assert len(drift.shown) == 6
        assert files(app).rows is None
        release.set()
        await settled(pilot)
        assert names(app) == TOP


@pytest.mark.parametrize("showing", ["1", "2"])
async def test_a_failed_read_clears_what_it_feeds(tmp_path, showing):
    fake = FakeChezmoi.drifted()
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press(showing)
        fake.fail("status", b"chezmoi: broken\n", binary="chezmoi")
        await pilot.press("g")
        await settled(pilot)
        for view in ("drift", "files"):
            assert text(app, f"#{view} #list-message") == "✗ chezmoi exited 1: chezmoi: broken"
        assert files(app).rows is None
        assert [e.text for e in app.session_log] == ["✗ chezmoi exited 1: chezmoi: broken"]


async def test_a_failed_files_read_leaves_drift(tmp_path):
    fake = FakeChezmoi.drifted()
    fake.managed["symlinks"] = "not json"
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        assert files(app).rows is None
        assert text(app, "#files #list-message").startswith("✗ chezmoi managed")
        assert len(app.query_one(DriftView).shown) == 6


@pytest.mark.parametrize("showing", ["1", "2"])
async def test_a_cancelled_read_keeps_the_earlier_data(tmp_path, showing):
    fake = FakeChezmoi.drifted()
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        fake.hold("status")
        await pilot.press(showing, "g", "escape")
        await settled(pilot)
        assert names(app) == TOP
        assert len(app.query_one(DriftView).shown) == 6
        assert text(app, "#log-line") == "refresh cancelled"


# --- Snapshot ---------------------------------------------------------------------------


def test_snapshot_files(tmp_path, snap_compare):
    async def opened(pilot) -> None:
        await settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".dir")
        await pilot.press("right", "j", "space")

    fake = fake_with_inner(upstream=set())
    assert snap_compare(make_app(fake, tmp_path), terminal_size=(120, 32), run_before=opened)
