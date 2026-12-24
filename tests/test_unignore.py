"""The ignore rules in effect, and taking one back out (spec §5 *Removing a rule*,
§6 Adopt *Ignore rules*, *Un-ignore*; DEC-45)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cheztui import ops, special
from cheztui.config import Config, SecretsConfig
from cheztui.ops import CommandResult, IgnoreRule, WriteOps, WritePlan
from cheztui.secrets import MASK
from tests.conftest import Scratch, requires_chezmoi
from tests.fake_write import FakeWrite
from tests.test_ops import recording
from tests.test_special import committed
from tests.test_write import SECRET, head, live_ops, snapshot

# --- Lines and rules ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("a", "a"),
        ("  a b\t", "a b"),
        ("a # c", "a"),
        ("a#b", "a#b"),
        ("a\\#b #c #d", "a\\#b"),
        ("  # c", ""),
        ("# c", ""),
        ("", ""),
        ("a\r", "a"),
        ("a\v#b", "a\v#b"),  # Go's `\s` has no vertical tab
        ("\u00a0a\u3000", "a"),
        ("a\x1f", "a\x1f"),  # a space to Python alone
        ("!a", "!a"),
        ("a\u2028b", "a\u2028b"),
    ],
)
def test_the_rule_on_a_line(line, rule):
    assert special.rule_on(line) == rule


def test_taking_lines_out_keeps_every_other_byte():
    old = b"\xffa\r\nb\n\n\x0cc\x85\nd"
    assert special.without_lines(old, ()) == old
    assert special.without_lines(old, (1, 3)) == b"\xffa\r\n\nd"
    assert special.without_lines(old, (4,)) == b"\xffa\r\nb\n\n\x0cc\x85\n"


# --- Live (real chezmoi and git, scratch setup) ------------------------------------------


def write_files(scratch: Scratch, files: dict[str, bytes | str]) -> None:
    for name, text in files.items():
        path = scratch.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())


async def found(scratch: Scratch, secrets: SecretsConfig | None = None) -> list[IgnoreRule]:
    files = await ops.ignore_rules(scratch.chezmoi(), secrets or SecretsConfig())
    assert [f.error for f in files if f.error is not None] == []
    return [r for f in files for r in f.rules]


async def unignore(write: WriteOps, scratch: Scratch, *texts: str) -> WritePlan:
    rules = {r.text: r for r in await found(scratch)}
    return await write.prepare_unignore([rules[t] for t in texts])


def why(plan: WritePlan) -> list[str | None]:
    return [e.excluded for e in plan.entries]


async def ran(write: WriteOps, plan: WritePlan) -> CommandResult:
    assert not plan.blocked, plan.error
    (done,) = (await write.execute(plan, confirmed=True)).results
    return done


@requires_chezmoi
@pytest.mark.parametrize("root", ["", "home"])
async def test_live_the_rules_are_what_chezmoi_reads(scratch: Scratch, root: str):
    """Each rule hides its own file, and each line that isn't one hides nothing."""
    if root:
        write_files(scratch, {".chezmoiroot": f"{root}\n"})
    top = f"{root}/" if root else ""
    rules = (
        "# a comment\r\n\r\nplain\r\n  spaced  \t# reason\nhash#in\n"
        "{{ if true }}\nin-if\n{{ end }}\n"
        '{{ if false }}\nnot-here\n{{ end }}\n{{ "comp" }}uted\nw*\n!wins\n\u00a0nbsp\u00a0\nlast'
    )
    listed = ["plain", "spaced", "hash#in", "in-if", "computed", "w*", "!wins", "nbsp", "last"]
    hidden = ("plain", "spaced", "hash#in", "in-if", "computed", "reason", "nbsp", "last")
    names = (*hidden, "wins", "not-here", "sub/deep", "sub/not", "from-tmpl", "partial")
    write_files(
        scratch,
        {
            **{f"{top}{n}": "x\n" for n in names},
            f"{top}.chezmoiignore": rules,
            f"{top}.chezmoiignore.tmpl": '{{ template "p" . }}\nfrom-tmpl\n',
            f"{top}sub/.chezmoiignore": "deep\n",
            f"{top}.chezmoitemplates/p": "partial",
        },
    )
    rows = [(r.file.relative, r.text) for r in await found(scratch)]
    assert rows == [
        *((".chezmoiignore", r) for r in listed),
        (".chezmoiignore.tmpl", "partial"),
        (".chezmoiignore.tmpl", "from-tmpl"),
        ("sub/.chezmoiignore", "deep"),
    ]
    managed = set(await scratch.chezmoi().managed(["files"]))
    assert managed == {"reason", "wins", "not-here", "sub/not"}


@requires_chezmoi
async def test_live_a_file_that_fails_fails_alone(scratch: Scratch):
    write_files(
        scratch,
        {
            ".chezmoiignore": f'a\n{{{{ fail "token = {SECRET}" }}}}\n',
            "sub/.chezmoiignore": "deep\n",
        },
    )
    broken, fine = await ops.ignore_rules(scratch.chezmoi(), SecretsConfig())
    assert (broken.rules, [r.text for r in fine.rules]) == ((), ["deep"])
    assert broken.error is not None
    assert SECRET not in repr(broken.error) + str(broken.error)


@requires_chezmoi
async def test_live_rules_from_two_files_go_in_a_commit_each(scratch: Scratch):
    root = b"# top\r\n{{ if true }}\n.a\r\n{{ end }}\n.b # why\n.c\n\xff\n# end"
    write_files(
        scratch,
        {**dict.fromkeys(("dot_a", "dot_b", "dot_c", "sub/deep"), "x\n"), ".chezmoiignore": root},
    )
    write_files(scratch, {"sub/.chezmoiignore": "deep"})
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)
    before = snapshot(scratch)
    write = live_ops(scratch)
    plan = await unignore(write, scratch, ".b", "deep", ".a")
    assert snapshot(scratch) == before
    assert (why(plan), plan.needs_confirmation) == ([None] * 3, True)
    assert [c.name for c in plan.commands] == ["2 rules", "rule deep"]
    assert "the next apply may write it" in plan.notes[0]
    diff = plan.entries[0].diff or ""
    assert [x.rstrip() for x in diff.split("\n") if x[:1] == "-"][1:] == ["-.a", "-.b # why"]
    outcome = await write.execute(plan, confirmed=True)
    assert [(r.outcome, r.state) for r in outcome.results] == [("ok", "committed")] * 2
    assert ops.command_line(outcome.results[1]).startswith("took out rule deep → ")
    assert scratch.git("rev-parse", "HEAD~2").stdout == before[0]
    assert (head(scratch)[1], committed(scratch)) == (
        "Update sub/.chezmoiignore",
        ["sub/.chezmoiignore"],
    )
    file = scratch.source / ".chezmoiignore"
    assert file.read_bytes() == b"# top\r\n{{ if true }}\n{{ end }}\n.c\n\xff\n# end"
    assert (scratch.source / "sub" / ".chezmoiignore").read_bytes() == b""
    assert set(await scratch.chezmoi().managed(["files"])) == {".a", ".b", "sub/deep"}
    assert not [p for p in scratch.home.iterdir() if p.name != ".config"]  # no target changed
    assert scratch.git("status", "--porcelain").stdout == ""


EDIT = "edit .chezmoiignore in Files instead"


@requires_chezmoi
@pytest.mark.parametrize(
    ("rules", "reason"),
    [
        ('{{ "x" }}\n', f"a template computes it: {EDIT}"),
        ("x\ny\n x # again\n", f".chezmoiignore has it more than once: {EDIT}"),
        ("{{ range (list 1 2) }}\nx\n{{ end }}\n", f".chezmoiignore has it more than once: {EDIT}"),
        (
            "{{ if true }}\nx\n{{ else }}\nx\n{{ end }}\n",
            f".chezmoiignore has it more than once: {EDIT}",
        ),
        (
            '{{/*\nx\n*/}}\n{{ "x" }}\n',
            f"taking its line out doesn't take out that rule alone: {EDIT}",
        ),
        (
            "{{ $s := `\nx\n` }}{{ $s }}\n{{ len $s }}\n",
            f"taking its line out doesn't take out that rule alone: {EDIT}",
        ),
    ],
)
async def test_live_a_rule_that_isnt_one_line_is_left_out(
    scratch: Scratch, rules: str, reason: str
):
    write_files(scratch, {".chezmoiignore": rules})
    scratch.commit_all("setup")
    before = snapshot(scratch)
    plan = await unignore(live_ops(scratch), scratch, "x")
    assert (why(plan), plan.commands, plan.needs_confirmation) == ([reason], (), True)
    assert snapshot(scratch) == before


IF = "{{- if env `ELSEWHERE` }}"  # false here, true on another machine


@requires_chezmoi
@pytest.mark.parametrize(
    "rules",
    [
        f"{IF}\ny\n{{{{- end -}}}}\nx\nz\n",  # yz there
        f"a\nx\n{IF}y{{{{ end }}}}\n",  # ay there
        "a\nx\n{{- if not (env `ELSEWHERE`) }}\ny\n{{- end }}z\n",  # az there
        "a\nx # {{ if env `ELSEWHERE` }}{{ `\\ny` }}{{ end }}\n",  # y goes too, there
        "# chezmoi:template:left-delimiter=<< right-delimiter=>>\n"
        "a\nx\n<<- if env `ELSEWHERE` >>y<< end >>\n",
    ],
)
async def test_live_a_rule_that_keeps_others_apart_elsewhere_is_left_out(
    scratch: Scratch, rules: str
):
    write_files(scratch, {".chezmoiignore": rules})
    scratch.commit_all("setup")
    before = snapshot(scratch)
    plan = await unignore(live_ops(scratch), scratch, "x")
    (reason,) = why(plan)
    assert reason == (
        f"without its line, the template could change another rule on some machine: {EDIT}"
    )
    assert plan.commands == ()
    assert snapshot(scratch) == before


@requires_chezmoi
@pytest.mark.parametrize(
    "rules",
    [
        f"a\nx\n{IF}\ny\n{{{{- end }}}}\nz\n",
        f"a\nx\n{IF}\ny\n{{{{- else }}}}\nw\n{{{{- end }}}}",
        f"{IF}\ny\n{{{{- end -}}}}\na\nx\nz\n",
    ],
)
async def test_live_a_rule_beside_a_harmless_trim_is_taken_out(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch, rules: str
):
    write_files(scratch, {".chezmoiignore": rules})
    scratch.commit_all("setup")
    monkeypatch.setenv("ELSEWHERE", "1")
    there = [r.text for r in await found(scratch)]
    monkeypatch.delenv("ELSEWHERE")
    write = live_ops(scratch)
    done = await ran(write, await unignore(write, scratch, "x"))
    assert done.outcome == "ok", done.error
    monkeypatch.setenv("ELSEWHERE", "1")
    assert [r.text for r in await found(scratch)] == [r for r in there if r != "x"]


@pytest.mark.parametrize(
    ("text", "lines", "can"),
    [
        ("a\nx\ny\n{{- if .c }}b{{ end }}", {1}, True),  # y still keeps them apart
        ("a\nx\ny\n{{- if .c }}b{{ end }}", {1, 2}, False),
        ("a\nx\n{{- /* }} */ -}}\nb", {1}, False),
        ('a\nx\n{{- $v := "}}" }}\nb', {1}, True),
        ("a\nx\n{{- .v }}\n", {1}, False),
        ("{{ range .l }}a\nx\n{{- end }}\n", {1}, False),  # the next round's a
        ("a\nx\n{{- if", {1}, False),
    ],
)
def test_lines_a_template_can_lose(text, lines, can):
    assert special.can_lose(text, lines) == can


@requires_chezmoi
async def test_live_a_removal_that_breaks_chezmoi_is_put_back(scratch: Scratch):
    write_files(
        scratch, {"dot_a": "x\n", ".chezmoiremove": ".a\n", ".chezmoiignore": "y\r\n.a\n# end"}
    )
    (scratch.home / ".a").write_text("x\n")
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)
    before = snapshot(scratch)
    write = live_ops(scratch)
    done = await ran(write, await unignore(write, scratch, ".a"))
    assert (done.outcome, done.state, done.commit) == ("failed", "no commit", None)
    assert done.error is not None
    assert done.error.startswith("chezmoi can't read its source without the rule: ")
    assert done.error.endswith("; .chezmoiignore is as it was")
    assert snapshot(scratch) == before
    assert scratch.run("status").stdout == ""


@requires_chezmoi
async def test_live_what_changes_during_the_preview(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
):
    write_files(scratch, {".chezmoiignore": '{{ env "RULE" }}\nx\ny\n'})
    scratch.commit_all("setup")
    file = scratch.source / ".chezmoiignore"
    write = live_ops(scratch)
    plan = await unignore(write, scratch, "x")
    stale = await found(scratch)

    monkeypatch.setenv("RULE", "x")  # the same bytes, another rendering
    done = await ran(write, plan)
    changed = "changed after the preview"
    assert (done.outcome, done.error) == ("refused", f"what .chezmoiignore renders to {changed}")
    monkeypatch.delenv("RULE")
    file.write_text("x\n")
    done = await ran(write, plan)
    assert (done.outcome, done.error) == ("refused", f".chezmoiignore {changed}")

    file.write_text("y\n")
    assert why(await write.prepare_unignore(stale)) == ["it isn't in effect now", None]
    file.write_text("{{ nope }}\n")
    (reason, _) = why(await write.prepare_unignore(stale))
    assert (reason or "").startswith(".chezmoiignore doesn't render now: ")
    file.unlink()
    assert why(await write.prepare_unignore(stale)) == ["it isn't in effect now"] * 2
    (scratch.root / "elsewhere").write_text("x\n")
    file.symlink_to(scratch.root / "elsewhere")
    (only,) = await found(scratch)
    assert why(await write.prepare_unignore([only])) == [
        "can't use .chezmoiignore: it is a symlink"
    ]
    file.unlink()
    os.mkfifo(file)  # chezmoi would wait on it for ever; cheztui doesn't
    assert why(await write.prepare_unignore([only])) == [
        "can't use .chezmoiignore: it isn't a regular file"
    ]


@requires_chezmoi
async def test_live_someone_elses_change_is_left_alone(
    scratch: Scratch, monkeypatch: pytest.MonkeyPatch
):
    write_files(scratch, {".chezmoiignore": "x\ny\n"})
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)
    file = scratch.source / ".chezmoiignore"
    write = live_ops(scratch)
    plan = await unignore(write, scratch, "x")
    unreadable = write._unreadable

    async def meanwhile():
        file.write_text("theirs\n")
        await unreadable()
        return ops._Stopped("no", "", "")

    read = write._read_rules

    async def just_before(*args):  # while chezmoi renders the file, before the write
        rules = await read(*args)
        file.write_text("x\ny\ntheirs\n")
        return rules

    with monkeypatch.context() as patch:
        patch.setattr(write, "_read_rules", just_before)
        done = await ran(write, plan)
    assert (done.outcome, done.error) == ("refused", ".chezmoiignore changed after the preview")
    assert file.read_text() == "x\ny\ntheirs\n"
    file.write_text("x\ny\n")

    monkeypatch.setattr(write, "_unreadable", meanwhile)
    done = await ran(write, plan)
    assert done.commit is None
    assert "changed meanwhile" in (done.error or "")
    assert file.read_text() == "theirs\n"


@requires_chezmoi
async def test_live_a_negated_rule_and_a_dry_run(scratch: Scratch):
    write_files(scratch, {".chezmoiignore": "*\n!.a\n", "dot_a": "x\n"})
    scratch.commit_all("setup")
    scratch.set_auto_commit(True)
    before = snapshot(scratch)
    cz, rec = recording(scratch)
    cz.dry_run = True
    write = live_ops(scratch, cz)
    plan = await unignore(write, scratch, "!.a")
    assert plan.entries[0].warnings == ("chezmoi may ignore more without it",)
    done = await ran(write, plan)
    assert (done.outcome, done.state) == ("dry run", "dry run")
    assert snapshot(scratch) == before
    assert not [c for c in rec.calls if "git" in c]
    write = live_ops(scratch)
    assert (await ran(write, await unignore(write, scratch, "!.a"))).outcome == "ok"
    assert await scratch.chezmoi().managed() == {}


async def test_a_dirty_tree_blocks(tmp_path: Path):
    fake = FakeWrite(source=tmp_path, work_tree=tmp_path, auto_commit=True, stray=["stray"])
    file = special.SpecialFile(tmp_path / ".chezmoiignore", ".chezmoiignore")
    plan = await fake.ops().prepare_unignore([IgnoreRule(file, "x", "x")])
    assert (plan.blocked, plan.commands, plan.entries[0].name) == (True, (), "x")
    assert {c[0] for c in fake.chezmoi_calls} == {"dump-config"}


@requires_chezmoi
async def test_live_a_secret_is_never_shown(scratch: Scratch):
    """Matched on its line, after a line break only Python sees, computed, in an
    `always_mask` file, or in a file that asks a password manager."""
    write_files(
        scratch,
        {
            ".chezmoiignore": f"plain\na\u2028token = {SECRET}\ntoken = {SECRET}\n"
            f'{{{{ "token" }}}} = {SECRET}-2\nother\n'
        },
    )
    scratch.commit_all("setup")
    rules = await found(scratch)
    assert [r.shown for r in rules][0::4] == ["plain", "other"]
    assert [MASK in r.shown for r in rules] == [False, True, True, True, False]
    assert SECRET not in repr(rules) + "".join(f"{r.shown}{r.key}" for r in rules)
    write = live_ops(scratch)
    plan = await write.prepare_unignore(rules)
    assert SECRET not in repr(plan)
    assert SECRET not in "".join(c.display + c.name for c in plan.commands)
    outcome = await write.execute(plan, confirmed=True)
    assert outcome.ok, outcome
    assert SECRET not in repr(outcome) + ops.report(outcome).line

    always = SecretsConfig(always_mask=(str(scratch.source / ".chezmoiignore"),))
    write_files(scratch, {".chezmoiignore": "BODY\nBODY-2\n"})
    rules = await found(scratch, always)
    assert [r.shown for r in rules] == [MASK, MASK]
    plan = await WriteOps(scratch.chezmoi(), Config(Path("/c"), secrets=always)).prepare_unignore(
        rules[:1]
    )
    assert plan.commands
    assert "BODY" not in repr(plan)

    write_files(scratch, {".chezmoiignore": '{{ if false }}{{ pass "x" }}{{ end }}\nBODY\n'})
    assert [r.shown for r in await found(scratch)] == [MASK]
