"""`c` and `X` in the Files view: the attribute picker and the typed destroy
(spec §5 Destroy, §6 Files *Attributes*; DEC-44, DEC-48, DEC-49)."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Input

from cheztui.config import Config, UiConfig
from cheztui.ops import Attribute, Attributes, Preflight, WriteEntry, WritePlan
from cheztui.runner import Completed
from cheztui.tui.app import CheztuiApp
from cheztui.tui.widgets.confirm import PreviewModal
from cheztui.tui.widgets.picker import AttributePicker, Changes
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_chezmoi import FakeChezmoi
from tests.fake_write import H, S, subcommand
from tests.test_tui import make_app
from tests.test_tui_actions import live_app, log_line, settled, until, until_modal, writes
from tests.test_tui_confirm import snapshot_root  # noqa: F401 (a fixture)
from tests.test_tui_files import go_to, names, root  # noqa: F401 (a fixture)

FILE = ("private", "readonly", "executable", "empty", "template", "create")


def answer_chattr(fake: FakeChezmoi, **has: set[str]) -> None:
    """`chattr`'s dry runs over regular files, each with the attributes `has` gives
    its name (`mine` for `.mine`); encryption isn't configured."""

    def reply(argv: tuple[str, ...], env) -> Completed | None:
        words = subcommand(argv)
        if words[:1] != ("chattr",) or "--dry-run" not in words:
            return None
        at = words.index("--")
        sign, name = words[at + 1][0], words[at + 1][1:]
        if name == "encrypted":
            return Completed(argv, 1, b"", b"chezmoi: encryption not configured\n")
        out = "".join(
            f"rename from dot_{Path(t).name[1:]}\n"
            for t in words[at + 2 :]
            if (name in has.get(Path(t).name[1:], set())) == (sign == "-")
        )
        return Completed(argv, 0, out.encode(), b"")

    fake.reply(reply)


async def until_picker(pilot: Pilot) -> AttributePicker:
    # On screen isn't yet drawn: a key pressed before it is would be lost.
    await until(
        pilot,
        lambda: isinstance(pilot.app.screen, AttributePicker) and pilot.app.screen.is_mounted,
    )
    screen = pilot.app.screen
    assert isinstance(screen, AttributePicker)
    return screen


async def until_asked(pilot: Pilot) -> PreviewModal:
    """The destroy preview, once what is typed goes to its input."""
    modal = await until_modal(pilot)
    await until(pilot, lambda: isinstance(pilot.app.focused, Input))
    return modal


async def open_files(pilot: Pilot, *selected: str) -> None:
    await settled(pilot)
    await pilot.press("2")
    for name in selected:
        await go_to(pilot, name)
        await pilot.press("space")


# --- The picker ------------------------------------------------------------------------


def found(*state: tuple[Attribute, bool | None]) -> Attributes:
    entry = WriteEntry(H / ".a", S / "dot_a", "chattr", True)
    return Attributes(WritePlan(Preflight(S, H, S, False, ()), (entry,)), state)


PICKS: tuple[tuple[tuple[tuple[Attribute, bool | None], ...], list[str], Changes], ...] = (
    ((("private", False),), ["space"], {"private": True}),
    ((("private", True), ("empty", False)), ["space"], {"private": False}),
    ((("private", False), ("empty", False)), ["j", "j", "space"], {"empty": True}),
    # Mixed: set, unset, then left as it is on each.
    ((("private", None),), ["space"], {"private": True}),
    ((("private", None),), ["space"] * 2, {"private": False}),
    ((("private", None), ("empty", False)), ["space"] * 3, {}),
    # One of a pair replaces the other, and gives it back.
    ((("once", True), ("onchange", False)), ["j", "space"], {"once": False, "onchange": True}),
    ((("once", True), ("onchange", False)), ["j", "space", "space"], {}),
    ((("private", False),), [], {}),
    ((), ["space", "j"], {}),
)


async def test_picking(tmp_path):
    app = make_app(FakeChezmoi.in_sync(), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        for state, keys, changes in PICKS:
            results: list[Changes | None] = []
            picker = AttributePicker(found(*state))
            await app.push_screen(picker, results.append)
            await pilot.press(*keys)
            assert picker.changes == changes, (state, keys)
            await pilot.press("enter")
            await pilot.pause()
            if changes:
                assert results == [changes]
            else:  # it opened all the same, and `enter` has nothing to do
                assert app.screen is picker
                await pilot.press("escape")
                await pilot.pause()
                assert results == [None]


# --- `c` --------------------------------------------------------------------------------


async def test_c_changes_a_mixed_selection_through_picker_and_preview(tmp_path, root):  # noqa: F811
    fake = FakeChezmoi.drifted(root)
    answer_chattr(fake, mine={"private", "empty"}, tool={"executable"})
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await open_files(pilot, ".mine", ".tool")
        # Selected, then hidden: never acted on (DEC-48).
        await go_to(pilot, ".dir")
        await pilot.press("right", "j", "space", "k", "left")
        await pilot.press("c")
        picker = await until_picker(pilot)
        assert picker.found.taken == (root / "home" / ".mine", root / "home" / ".tool")
        assert picker.start == {
            **dict.fromkeys(FILE, False),
            "private": None,
            "empty": None,
            "executable": None,
        }
        await pilot.press("j", "space", "enter")  # readonly
        modal = await until_modal(pilot)
        assert "Only the source changes" in str(modal.query_one("#preview-notes").render())
        assert writes(fake) == []
        await pilot.press("enter")
        await settled(pilot)
        targets = (str(root / "home" / ".mine"), str(root / "home" / ".tool"))
        assert writes(fake) == [("chattr", "--", "+readonly", *targets)]
        assert log_line(app).startswith("changed attributes of 2 targets")


async def test_esc_at_the_picker_or_its_preview_runs_nothing(tmp_path, root):  # noqa: F811
    fake = FakeChezmoi.drifted(root)
    answer_chattr(fake)
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await open_files(pilot)
        await go_to(pilot, ".mine")
        await pilot.press("c")
        await until_picker(pilot)
        await pilot.press("space", "escape")
        await settled(pilot)
        assert log_line(app) == "attributes left as they are"
        await pilot.press("c")
        await until_picker(pilot)
        await pilot.press("space", "enter")
        await until_modal(pilot)
        await pilot.press("escape")
        await settled(pilot)
        assert log_line(app) == "preview cancelled"
        assert writes(fake) == []


async def test_a_blocked_tree_shows_the_stray_files_not_the_picker(tmp_path, root):  # noqa: F811
    fake = FakeChezmoi.drifted(root, stray=["dot_stray"], auto_commit=True)
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await open_files(pilot)
        await go_to(pilot, ".mine")
        for key in ("c", "X"):
            await pilot.press(key)
            modal = await until_modal(pilot)
            assert modal.plan.blocked
            assert not modal.query(Input)
            await pilot.press("enter", "escape")
            await settled(pilot)
        assert fake.writes == []


async def test_neither_key_is_drifts_nor_works_on_an_external(tmp_path, root):  # noqa: F811
    fake = FakeChezmoi.drifted(root)
    fake.managed["externals"] = '{".link": {"absolute": "%s"}}' % (root / "home" / ".link")
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("c", "X")
        await settled(pilot)
        await pilot.press("2")
        await go_to(pilot, ".link")
        await pilot.press("c", "X")
        await settled(pilot)
        assert app.screen is app.screen_stack[0]
        assert fake.writes == []


# --- `X` --------------------------------------------------------------------------------


async def test_a_destroy_runs_only_once_its_word_is_typed(tmp_path, root):  # noqa: F811
    fake = FakeChezmoi.drifted(root)
    app = make_app(fake, tmp_path)
    async with app.run_test() as pilot:
        await open_files(pilot)
        await go_to(pilot, ".mine")
        await pilot.press("X")
        modal = await until_asked(pilot)
        assert "Other machines keep their copy" in str(modal.query_one("#preview-notes").render())
        await pilot.press("enter", *"destro", "enter")
        await pilot.pause()
        assert app.screen is modal
        await pilot.press("escape")
        await settled(pilot)
        assert writes(fake) == []

        await pilot.press("X")
        await until_asked(pilot)
        await pilot.press(*"destroy", "enter")
        await settled(pilot)
        assert writes(fake) == [("destroy", "--force", str(root / "home" / ".mine"))]
        assert log_line(app).startswith("destroyed ~/.mine")


async def test_a_refused_destroy_says_why_and_asks_for_nothing(tmp_path, root):  # noqa: F811
    fake = FakeChezmoi.drifted(root)
    app = make_app(fake, tmp_path)
    (root / "home" / ".dir").mkdir()
    (root / "home" / ".dir" / "notes").write_text("mine\n")
    async with app.run_test() as pilot:
        await open_files(pilot)
        await go_to(pilot, ".dir")
        await pilot.press("X")
        modal = await until_modal(pilot)
        shown = str(modal.query_one("#entry-0").render())
        assert "left out: holds what chezmoi doesn't manage: notes" in shown
        assert not modal.query(Input)
        await pilot.press("enter", "escape")
        await settled(pilot)
        assert writes(fake) == []


@requires_chezmoi
async def test_live_change_an_attribute_then_destroy(scratch: Scratch, monkeypatch):
    monkeypatch.setenv("HOME", str(scratch.home))
    app = live_app(scratch)
    async with app.run_test() as pilot:
        await open_files(pilot)
        await go_to(pilot, ".mine")
        await pilot.press("c")
        await until_picker(pilot)
        await pilot.press("space", "enter")
        await until_modal(pilot)
        await pilot.press("enter")
        await settled(pilot)
        assert (scratch.source / "private_dot_mine").exists()
        assert log_line(app).startswith("changed attributes of ~/.mine → ")

        await go_to(pilot, ".mine")
        await pilot.press("X")
        await until_asked(pilot)
        await pilot.press(*"destroy", "enter")
        await settled(pilot)
        assert not (scratch.home / ".mine").exists()
        assert not (scratch.source / "private_dot_mine").exists()
        assert log_line(app).startswith("destroyed ~/.mine → ")
        assert ".mine" not in names(app)


# --- Snapshots --------------------------------------------------------------------------


@pytest.fixture
def snapshot_files(snapshot_root: Path) -> CheztuiApp:  # noqa: F811
    fake = FakeChezmoi.drifted(snapshot_root)
    answer_chattr(fake, mine={"private"}, tool={"executable"})
    gone = "diff --git a/.mine b/.mine\ndeleted file mode 100644\n--- a/.mine\n+++ /dev/null\n"
    target = snapshot_root / "home" / ".mine"
    fake.previews["destroy"] = {target: gone + "@@ -1 +0,0 @@\n-mine\n"}
    config = Config(snapshot_root / "config.toml", ui=UiConfig())
    return CheztuiApp(config, fake.chezmoi(), git_runner=fake.git_runner)


def test_snapshot_picker(snap_compare, snapshot_files):
    async def picked(pilot: Pilot) -> None:
        await open_files(pilot, ".mine", ".tool")
        await pilot.press("c")
        await until_picker(pilot)
        await pilot.press("j", "space")

    assert snap_compare(snapshot_files, terminal_size=(120, 32), run_before=picked)


def test_snapshot_destroy(snap_compare, snapshot_files):
    async def asked(pilot: Pilot) -> None:
        await open_files(pilot, ".mine")
        await pilot.press("X")
        await until_asked(pilot)

    assert snap_compare(snapshot_files, terminal_size=(120, 32), run_before=asked)
