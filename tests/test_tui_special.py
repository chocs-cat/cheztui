"""The `chezmoi` group and `i` in the Files view (spec §6 Files *Special files*,
*Ignore*; DEC-43, DEC-48, DEC-51)."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.pilot import Pilot

from cheztui.config import Config, UiConfig
from cheztui.secrets import MASK
from cheztui.tui.app import CheztuiApp
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_chezmoi import FakeChezmoi
from tests.test_tui import TOKEN, make_app
from tests.test_tui_actions import Terminal, live_app, log_line, settled, until_modal
from tests.test_tui_confirm import snapshot_root  # noqa: F401 (a fixture)
from tests.test_tui_files import (
    TOP,
    body,
    files,
    go_to,
    head,
    key_bar,
    lines,
    names,
    root,  # noqa: F401 (a fixture)
    targets,
)

GROUP = "chezmoi"


def with_special(at: Path, **kwargs) -> FakeChezmoi:
    fake = FakeChezmoi.drifted(at, **kwargs)
    source = at / "source"
    (source / ".chezmoitemplates").mkdir(parents=True)
    (source / ".chezmoiignore").write_text("README.md\n")
    (source / ".chezmoidata.toml").write_text(f'token = "{TOKEN}"\n')
    (source / ".chezmoitemplates" / "part").write_text("part\n")
    return fake


def shown(app: CheztuiApp) -> list[str]:
    """Each line's name as the list shows it, the group's files by relative path."""
    return [n.label or n.target.name for n in files(app).shown]


async def to_line(pilot: Pilot, name: str) -> None:
    app = pilot.app
    assert isinstance(app, CheztuiApp)
    await pilot.press(*["k"] * len(shown(app)), *["j"] * shown(app).index(name))


async def open_group(pilot: Pilot, name: str) -> None:
    await settled(pilot)
    await pilot.press("2")
    await to_line(pilot, GROUP)
    await pilot.press("right")
    await to_line(pilot, name)
    await settled(pilot)


async def test_the_group_is_viewed_and_edited_and_nothing_else(tmp_path, root):  # noqa: F811
    app = make_app(with_special(root), tmp_path)
    app.terminal_runner = terminal = Terminal()
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        assert lines(app)[0] == "▸ chezmoi  its own files"
        assert names(app)[1:] == TOP
        await open_group(pilot, ".chezmoidata.toml")
        assert shown(app)[:4] == [
            GROUP,
            ".chezmoidata.toml",
            ".chezmoiignore",
            ".chezmoitemplates/part",
        ]
        assert "one of chezmoi's own files" in head(app)
        assert (TOKEN in body(app), MASK in body(app)) == (False, True)
        await pilot.press("R")
        await settled(pilot)
        assert TOKEN in body(app)
        await pilot.press("j", "k")
        await settled(pilot)
        assert TOKEN not in body(app)
        assert TOKEN not in repr(files(app).bodies) + repr(app.session_log)

        # `e` alone works, on the group's line nothing does.
        assert key_bar(app).startswith("e Edit  space Select")
        view = files(app)
        actions = [k.action for k in view.KEYS if k.action not in ("edit", "expand")]
        assert [a for a in actions if view.check_action(a, ())] == []
        await pilot.press("space")
        assert (view.selected, targets(app)) == (set(), [])
        await to_line(pilot, GROUP)
        assert [a for a in (*actions, "edit") if view.check_action(a, ())] == []

        # A selection elsewhere is what actions take, never the file under the cursor.
        await to_line(pilot, ".mine")
        await pilot.press("space")
        await to_line(pilot, ".chezmoiignore")
        assert targets(app) == [".mine"]
        await pilot.press("e")
        await settled(pilot)
        assert [c[-1] for c in terminal.calls] == [str(root / "source" / ".chezmoiignore")]
        assert log_line(app).startswith("edited ")


async def test_the_filter_finds_a_special_file(tmp_path, root):  # noqa: F811
    app = make_app(with_special(root), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2", "slash", *"part", "enter")
        assert shown(app) == [GROUP, ".chezmoitemplates/part"]


async def test_the_group_outlives_a_failed_read(tmp_path, root):  # noqa: F811
    fake = with_special(root)
    app = make_app(fake, tmp_path)
    app.terminal_runner = terminal = Terminal()
    fake.fail("managed", b"chezmoi: .chezmoiignore:1: [: invalid pattern\n")
    async with app.run_test() as pilot:
        await open_group(pilot, ".chezmoiignore")
        assert len(shown(app)) == 4
        message = app.query_one("#files #list-message")
        assert message.display
        assert "invalid pattern" in str(getattr(message, "render", str)())
        assert body(app) == "README.md"
        await pilot.press("e")
        await settled(pilot)
        assert len(terminal.calls) == 1


async def test_i_is_files_own(tmp_path, root):  # noqa: F811
    app = make_app(with_special(root), tmp_path)
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("i")
        await settled(pilot)
        assert app.screen is app.screen_stack[0]
        assert "ignore" not in {k.action for k in app.view.KEYS}


@requires_chezmoi
async def test_live_ignore_a_selection_then_break_and_mend_the_rules(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("HOME", str(scratch.home))
    editor = scratch.root / "editor"
    monkeypatch.setenv("VISUAL", str(editor))

    def editor_writes(line: str) -> None:
        editor.write_text(f'#!/bin/sh\necho "{line}" > "$1"\n')
        editor.chmod(0o755)

    app = live_app(scratch)
    rules = scratch.source / ".chezmoiignore"
    async with app.run_test() as pilot:
        await settled(pilot)
        await pilot.press("2")
        # Selected and then hidden in a closed directory: never acted on (DEC-48).
        await go_to(pilot, ".dir")
        await pilot.press("right", "j", "space", "k", "left")
        for name in (".mine", ".tool"):
            await go_to(pilot, name)
            await pilot.press("space")
        await pilot.press("i")
        modal = await until_modal(pilot)
        assert "both stay" in str(modal.query_one("#preview-notes").render())
        assert "+.mine\n+.tool" in str(modal.query_one("#preview-diff").render())
        await pilot.press("escape")
        await settled(pilot)
        assert not rules.exists()
        await pilot.press("i")
        await until_modal(pilot)
        await pilot.press("enter")
        await settled(pilot)
        assert log_line(app).startswith("ignored 2 targets → ")
        assert rules.read_text() == ".mine\n.tool\n"
        assert not {".mine", ".tool"} & set(shown(app))
        assert (scratch.home / ".mine").exists()

        editor_writes("[")
        await open_group(pilot, ".chezmoiignore")
        await pilot.press("e")
        await settled(pilot)
        assert any("the change is kept, uncommitted" in e.text for e in app.session_log)
        assert body(app) == "["  # still there to mend
        assert ".dir" not in shown(app)
        editor_writes(".tool")
        await pilot.press("e")
        await settled(pilot)
        assert body(app) == ".tool"
        assert log_line(app).startswith("edited ")
        assert ".mine" in shown(app)
        assert scratch.git("status", "--porcelain").stdout == ""


def test_snapshot_special(snap_compare, snapshot_root):  # noqa: F811
    fake = with_special(snapshot_root, upstream=set())
    config = Config(snapshot_root / "config.toml", ui=UiConfig())
    app = CheztuiApp(config, fake.chezmoi(), git_runner=fake.git_runner)

    async def opened(pilot: Pilot) -> None:
        await open_group(pilot, ".chezmoidata.toml")

    assert snap_compare(app, terminal_size=(120, 32), run_before=opened)
