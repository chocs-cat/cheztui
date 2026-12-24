"""The Files view: switching, the tree, its filter and selection, and its reads
(spec §4 List, §6 Files; DEC-20, DEC-42, DEC-48)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from textual.content import Content

from cheztui import ops
from cheztui.runner import Completed
from cheztui.secrets import MASK
from cheztui.tui.app import CheztuiApp
from cheztui.tui.screens import HelpScreen
from cheztui.tui.views.base import FilterInput, RowList
from cheztui.tui.views.drift import DriftView
from cheztui.tui.views.files import FilesView
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_chezmoi import FakeChezmoi
from tests.test_chezmoi_reads import HOME, ROOT
from tests.test_tui import TOKEN, make_app, settled, text
from tests.test_tui_actions import (
    Terminal,
    live_app,
    log_line,
    until_modal,
    writes,
)
from tests.test_tui_actions import settled as act_settled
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
        assert screen_text(app).startswith("Files\n")
        assert "←/→" in screen_text(app)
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


async def test_a_filter_leaves_no_directory_to_open_or_close(tmp_path):
    """The key bar offers only keys that work now (DEC-3); `←` still goes up."""
    app = make_app(FakeChezmoi.drifted(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".dir")
        assert "Open" in key_bar(app)
        await pilot.press("slash", *"inner", "enter")
        assert current(app) == ".dir"
        assert "←/→" not in key_bar(app)
        assert not files(app).check_action("collapse", ())  # nothing above it either
        await pilot.press("j", "left")
        assert current(app) == ".dir"
        await pilot.press("slash", "escape")
        assert "Open" in key_bar(app)
        await pilot.press("right")
        assert "Close" in key_bar(app)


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


# --- The detail (spec §6 Files Detail; DEC-34) ------------------------------------------


def head(app: CheztuiApp) -> str:
    return text(app, "#files #detail-head")


def body(app: CheztuiApp) -> str:
    return text(app, "#files #detail-body")


def one_file(
    tmp_path: Path, name: str = ".conf", contents: bytes = b"", *, kind: str | None = None
) -> FakeChezmoi:
    """A clean entry with a source under `tmp_path`, in the `--include` list `kind` if given."""
    dest, source = tmp_path / "home", tmp_path / "source"
    fake = FakeChezmoi.in_sync(source=source, dest=dest, work_tree=source)
    listed = json.dumps(
        {
            name: {
                "absolute": str(dest / name),
                "sourceAbsolute": str(source / name),
                "sourceRelative": name,
            }
        }
    )
    fake.managed[None] = listed
    if kind is not None:
        fake.managed[kind] = listed
    fake.cat[dest / name] = contents
    return fake


def commit_reply(fake: FakeChezmoi) -> None:
    def reply(argv, env):
        if argv[0] == "git" and "--format=%H%x00%s%x00%cs" in argv:
            return Completed(argv, 0, b"c" * 40 + b"\0add conf\0" + b"2026-12-01\n", b"")
        return None

    fake.reply(reply)


async def test_the_head_says_what_the_entry_is(tmp_path):
    fake = one_file(tmp_path, contents=b"a = 1\n")
    commit_reply(fake)
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / ".conf").write_text("a = 1\n")
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await settled(pilot)
        assert head(app).splitlines()[1:] == [
            f"source      {tmp_path}/source/.conf",
            "attributes  file",
            "size        6 bytes",
            'commit      ccccccc 2026-12-01 "add conf"',
        ]
        assert body(app) == "a = 1"


async def test_a_drifted_entry_shows_its_diff_and_v_its_contents(tmp_path):
    fake = FakeChezmoi.drifted()
    fake.cat[HOME / ".mine"] = b"mine\n"
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".mine")
        await settled(pilot)
        assert "you changed the target" in head(app)
        assert "fix         re-add" in head(app)
        assert "-edited in home" in body(app)
        assert "View" in key_bar(app)
        await pilot.press("v")
        await settled(pilot)
        assert body(app) == "mine"
        assert "Diff" in key_bar(app)
        await pilot.press("v")
        await settled(pilot)
        assert "-edited in home" in body(app)


async def test_a_clean_secret_is_masked_until_r_and_again_on_leaving(tmp_path):
    fake = one_file(tmp_path, contents=f"token = {TOKEN}\nplain = 1\n".encode())
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await settled(pilot)
        assert body(app) == f"token = {MASK}\nplain = 1"
        await pilot.press("R")
        await settled(pilot)
        assert TOKEN in body(app)
        assert "revealed" in head(app)
        await pilot.press("1", "2")
        await settled(pilot)
        assert body(app) == f"token = {MASK}\nplain = 1"
        assert TOKEN not in repr(files(app).bodies) + repr(app.session_log)


@pytest.mark.parametrize(
    ("name", "kind"), [(".env", None), (".conf", "encrypted")], ids=["glob", "enc"]
)
async def test_an_always_mask_or_encrypted_file_is_masked_whole(tmp_path, name, kind):
    fake = one_file(tmp_path, name, b"one\ntwo\n", kind=kind)
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await settled(pilot)
        assert body(app) == f"{MASK}\n{MASK}"


async def test_a_row_whose_tags_change_during_a_read_never_shows_the_old_body(tmp_path):
    fake = one_file(tmp_path, contents=b"plaintext\n")
    release = fake.hold("cat")
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await eventually(lambda: files(app).rows is not None)
        await pilot.press("2")
        await eventually(lambda: ("cat", str(tmp_path / "home" / ".conf")) in fake.chezmoi_calls)
        fake.managed["encrypted"] = fake.managed[None]
        await pilot.press("g")
        release.set()
        await settled(pilot)
        assert body(app) == MASK
        assert "plaintext" not in repr(files(app).bodies)


@pytest.mark.parametrize(
    ("include", "what"), [("dirs", "a directory"), ("remove", "a removed target")]
)
async def test_what_has_no_contents_says_so(tmp_path, include, what):
    fake = one_file(tmp_path, kind=include)
    fake.fail("cat", b"chezmoi: not a file, script, or symlink\n")
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        await settled(pilot)
        assert body(app) == f"({what} has no contents)"
        assert app.session_log == []


async def test_nothing_is_read_for_the_view_off_screen(tmp_path):
    fake = one_file(tmp_path)
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        assert not any(c[:1] == ("cat",) for c in fake.chezmoi_calls)


@requires_chezmoi
async def test_live_last_commit(scratch: Scratch):
    (scratch.source / "dot_[x]").write_text("x\n")
    (scratch.source / "dot_x").write_text("x\n")
    scratch.commit_all("first")
    (scratch.source / "dot_x").write_text("y\n")
    scratch.commit_all("second")
    found = await ops.last_commit(scratch.source, scratch.source / "dot_[x]")
    assert found is not None
    assert found[0].subject == "first"  # the name is taken literally
    assert await ops.last_commit(scratch.source, scratch.source / "dot_new") is None


# --- Drift's actions (spec §6 Files *Drift's actions*; DEC-29, DEC-42, DEC-48) ----------


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "scratch" / "home"))
    return tmp_path / "scratch"


def acting_app(root: Path, tmp_path: Path, **flags) -> tuple[CheztuiApp, FakeChezmoi, Terminal]:
    fake = FakeChezmoi.drifted(root)
    app = make_app(fake, tmp_path, **flags)
    terminal = Terminal()
    app.terminal_runner = terminal
    return app, fake, terminal


async def test_the_key_bar_shows_what_the_entry_takes(tmp_path, root):
    app, *_ = acting_app(root, tmp_path)
    async with app.run_test() as pilot:
        await act_settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".mine")
        assert key_bar(app).startswith("enter Fix  a Apply  r Re-add  m Merge  e Edit  d Full diff")
        await go_to(pilot, ".link")  # in sync: nothing to fix
        assert key_bar(app).startswith("e Edit  d Full diff  space Select")
        await pilot.press("question_mark")
        assert "Edit the source without applying" in screen_text(app)


async def test_a_mixed_selection_applies_only_what_drifted(tmp_path, root):
    app, fake, _ = acting_app(root, tmp_path)
    async with app.run_test() as pilot:
        await act_settled(pilot)
        await pilot.press("2")
        for name in (".link", ".tool"):
            await go_to(pilot, name)
            await pilot.press("space")
        await pilot.press("a")
        modal = await until_modal(pilot)
        assert {e.target.name: e.excluded for e in modal.plan.entries} == {
            ".link": "in sync",
            ".tool": None,
        }
        await pilot.press("enter")
        await act_settled(pilot)
        assert writes(fake) == [
            ("apply", "--force", "--recursive=false", str(root / "home" / ".tool"))
        ]
        assert files(app).selected == set()


async def test_enter_on_an_entry_in_sync_does_nothing(tmp_path, root):
    app, fake, _ = acting_app(root, tmp_path)
    async with app.run_test() as pilot:
        await act_settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".link")
        await pilot.press("enter")
        await act_settled(pilot)
        assert app.screen is app.screen_stack[0]
        assert fake.writes == []


async def test_a_selected_row_in_a_collapsed_directory_is_not_acted_on(tmp_path, root):
    app, *_ = acting_app(root, tmp_path)
    async with app.run_test() as pilot:
        await act_settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".dir")
        await pilot.press("right", "j", "space", "k", "left")
        await go_to(pilot, ".mine")
        await pilot.press("space", "x")
        modal = await until_modal(pilot)
        assert [e.target.name for e in modal.plan.entries] == [".mine"]


async def test_o_edits_the_source_in_the_terminal_without_applying(tmp_path, root):
    app, _, terminal = acting_app(root, tmp_path)
    async with app.run_test() as pilot:
        await act_settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".link")
        await pilot.press("o")
        await act_settled(pilot)
        assert [c[2:] for c in terminal.calls] == [
            ("edit", "--apply=false", "--watch=false", str(root / "home" / ".link"))
        ]
        assert log_line(app) == "edited ~/.link (no commit)"


async def test_o_launches_nothing_under_dry_run(tmp_path, root):
    app, _, terminal = acting_app(root, tmp_path, dry_run=True)
    async with app.run_test() as pilot:
        await act_settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".link")
        await pilot.press("o")
        await act_settled(pilot)
        assert terminal.calls == []
        assert log_line(app) == "would edit ~/.link (dry run)"


@requires_chezmoi
async def test_live_fix_forget_and_edit_source_from_files(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOME", str(scratch.home))
    editor = scratch.root / "editor"
    editor.write_text('#!/bin/sh\necho "# edited" >> "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("EDITOR", str(editor))
    monkeypatch.setenv("VISUAL", str(editor))
    app = live_app(scratch)
    # `o` must not apply even where chezmoi is configured to.
    scratch.config.write_text(scratch.config.read_text() + "[edit]\n    apply = true\n")
    async with app.run_test() as pilot:
        await act_settled(pilot)
        await pilot.press("2")

        await go_to(pilot, ".tool")
        await pilot.press("enter")
        await until_modal(pilot)
        await pilot.press("enter")
        await act_settled(pilot)
        assert (scratch.home / ".tool").read_text() == "#!/bin/sh\necho tool\necho more\n"

        await go_to(pilot, ".dir")
        await pilot.press("x")
        modal = await until_modal(pilot)
        assert [e.target.name for e in modal.plan.entries] == [".dir", "inner"]
        await pilot.press("enter")
        await act_settled(pilot)
        assert ".dir" not in names(app)
        assert (scratch.home / ".dir" / "inner").exists()

        await go_to(pilot, ".mine")
        before = (scratch.home / ".mine").read_text()
        await pilot.press("o")
        await act_settled(pilot)
        assert (scratch.home / ".mine").read_text() == before
        assert (scratch.source / "dot_mine").read_text() == "mine\n# edited\n"
        assert log_line(app).startswith("edited ~/.mine → ")


async def test_a_read_ending_as_the_app_closes_renders_nothing(tmp_path):
    app = make_app(FakeChezmoi.drifted(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        # What quitting leaves behind: the app still running, a view's widgets gone.
        await app.query_one(DriftView).remove_children()
        app._finish(app._read_id, [])
        app._render_frame()
        app._render_key_bar()
        app.query_one(DriftView).reset_detail()
