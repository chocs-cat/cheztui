# Contributing

Outside pull requests aren't taken yet; [issues](https://github.com/johnfoland/cheztui/issues)
and bug reports are welcome.

## Setup

```sh
uv sync
make check                    # everything below, as CI runs it
uv run pytest                 # add -n 5 for five processes, as make check does
uv run ruff check . && uv run ruff format --check .
uv run ty check               # types (ty is pinned: it's pre-1.0)
uv run cheztui --help         # the dev install
```

The design is [docs/spec.md](docs/spec.md). Its §10 lays out the modules,
each depending only on the ones above it; they arrive with the milestones:

| Module | Role |
|---|---|
| `runner.py` | the async subprocess runner `chezmoi.py` and `git.py` share, which tests can swap, and `run`, which the CLI and the TUI start their event loop with |
| `chezmoi.py` | async wrapper over the `chezmoi` binary, with typed parsers for its output |
| `git.py` | source-repo queries: porcelain status, ahead/behind, log, `HEAD` |
| `config.py` | `~/.config/cheztui/config.toml`, loaded and saved with tomlkit |
| `edit.py` | the ops-spec engine and the `_editor` entry point |
| `special.py` | chezmoi's special files: finding them, the text of ignore and remove rules and the rules in a file, the editor to open |
| `secrets.py`, `watch.py` | masking, file watching |
| `state.py`, `preview.py` | chezmoi's persistent state (v0.3) and new-machine previews (v0.5); not written yet |
| `ops.py` | the operations, returning dataclasses |
| `cli.py` | argparse front end, human and `--json` output |
| `tui/` | the Textual app, its views and widgets |

The CLI and the TUI both go through `ops`, so put behaviour changes there.

In `tui/`, `app.py` is the frame (header, view tabs, log line, key bar),
its reads and its one write worker, with the terminal runner
(`run_in_terminal`, the app's `terminal_runner`) that runs edit, merge and
`d` under `App.suspend()`; `keys.py` declares every key once, and the
Textual bindings, the key bar, help and the palette are all generated from
it; `views/base.py` is the list and detail panes with the filter and the
selection; `views/entry.py` adds what the views of chezmoi's entries share,
Drift's actions and the detail's masked body and its reads; `views/tree.py`
is a list that opens and closes as a tree; `drift.py`, `files.py` (the tree of
everything managed, under a group of chezmoi's own special files) and
`adopt.py` (the tree of what isn't managed and the ignore rules under it, read
apart from the rest) fill them; `widgets/diff.py` colours a unified diff by line
kind, `widgets/confirm.py` is the preview modal over a `WritePlan`, and
`widgets/picker.py` the attribute and flag pickers;
`screens.py` holds help, the palette and the session log, and
`settings.py` the settings screen.

Every write goes through `ops.WriteOps` (spec §5 Write flow; DEC-8,
DEC-27 to DEC-30), one instance per front end:

- `preflight()` reads chezmoi's effective source, destination and working
  tree from `dump-config`, and the stray files from `git status` in that
  working tree. With auto-commit on (`git.autoCommit` or `git.autoPush`) a
  dirty tree blocks; with it off the stray files are a warning. A failed
  read raises, its output masked; it never counts as a clean tree.
- `prepare(action, rows)`, `prepare_defaults(rows)` and
  `prepare_apply_all(rows)` turn Drift rows, or the managed entries Files
  lists, into a `WritePlan`: eligible
  and excluded entries, each target's masked dry-run preview, and the exact
  argv of one command per action group. Previews run only after a
  pre-flight that doesn't block. `WritePlan.with_selection` re-ticks a plan
  without running anything.
- Every method that prepares something and can meet chezmoi's state lock is
  marked `@_prepares`: when one of its commands finds the lock held, it waits
  for the other write and starts over from the pre-flight (`Chezmoi.afresh`,
  spec §10). Never retry a dry run by itself: under auto-commit it commits
  whatever is uncommitted by then.
- `read_attributes(rows)` asks chezmoi what the attribute picker shows, after
  a pre-flight, and `prepare_attributes` plans the changes as one `chattr`
  (spec §6 *Attributes*, DEC-49).
- `execute(plan, confirmed=…)` re-runs the pre-flight before each command,
  runs it once, and reports the commit from `HEAD` before and after, the
  push state, and masked output, stopping at the first failure. A plan
  only describes a write; executing it always checks again, and never waits
  for the lock. For an action in `CHANGES_BEFORE_LOCK` it first checks that
  the lock is free, since chezmoi would change files and only then fail on it.
  It does the same before setting `exact` on a directory that holds a pipe or
  the like, since checking that takes a dry run. For a scripted edit without
  `--allow-drift` it then reads the target's status again. Keep both ahead of
  the pre-flight and the others: chezmoi can wait a second in them, and no
  check may be older than a wait.
- Scripted `edit` and `add` (§8) build one-entry plans and execute through
  the same path, with verification afterwards. Scripted edits use the
  internal `_editor`, a 0600 temporary spec and an expected-result hash
  (DEC-18, DEC-31). For an encrypted file `_editor` also records which decrypted
  copy it was given, and `edit.empty_copy` empties it if a stopped chezmoi left
  it: chezmoi's files are never deleted.
- The CLI gives `WriteOps` a `runner.Guard`, which runs a scripted write and its
  verification without the terminal, handles Ctrl-C, and can stop them (spec §5
  *Ctrl-C and the terminal*, DEC-55). The TUI has none. It never gives Ctrl-C
  back: once `guard.started`, the CLI's exit code comes from the result, so a
  failure after the write goes in the result and is never raised.
- Each `WriteCommand.env` reaches only its command.
- Interactive writes (edit, merge) take a front end's runner
  (`interactive_runner`, plus `interactive_env`); `chezmoi.py` still builds
  the argv, and `ops` still owns the pre-flight and the result. In dry-run
  mode they never start.

chezmoi has no command that edits its own special files (`.chezmoiignore`
and the rest), so for those `WriteOps` writes the file, checks that chezmoi
can still read its source, then commits that one file through `chezmoi git`
(spec §5 *Special files*, DEC-43). `prepare_special(file)` plans an edit in
the user's editor; it executes like any interactive write.
`prepare_ignore(rows)` plans ignore rules, previewed as the file's diff; one
that chezmoi rejects, or that leaves its target managed, is taken back out.
`prepare_ignore_unmanaged(rows)` does the same for what chezmoi doesn't manage
yet, where a rule fails when chezmoi still lists the entry.
`prepare_remove(rows)` plans `.chezmoiremove` rules for the same entries; one
fails unless chezmoi would then delete exactly what was chosen (DEC-53).
`ignore_rules()` reads the ignore rules in effect, rendered through chezmoi, and
`prepare_unignore(rules)` plans taking some out: the file must then render to the
same rules less those, or it is put back.

`read_add(rows)` and `prepare_add(rows, flags)` add unmanaged entries: the
flags they can all take, then one `chezmoi add` for the selection. They share
the dry run and the masking with `cheztui add`, and just before any `add` runs,
`execute` checks again that nothing it names has become managed.

Plans and results hold masked text only: raw chezmoi output stays inside
the write path. The scripted CLI commands and the views' actions
drive `WriteOps`, and both word a command's result with `ops.outcome_line`
(DEC-35); the TUI only lays out, suspends and logs. Tests also drive
`WriteOps` directly, with `tests/fake_write.py` for fakes and the scratch
setup for the real binary.

TUI tests run the app with `App.run_test()` on `tests/fake_chezmoi.py`,
which extends the write path's fake to answer chezmoi's and git's reads
from a canned state; its `drifted()` state replays the recorded fixtures,
and `drifted(root)` puts them under a real root with the home's files
created, so eligibility sees what chezmoi left. Tests replace the app's
`terminal_runner`, since a headless run can't suspend. A conftest fixture
makes the app's watcher a fake from `tests/watching.py`, whose `due()`
stands in for a change; the tests that watch real files set
`app.watcher_factory` to `watch.Watcher` and use that file's helpers,
which poll rather than sleep and show a missing refresh with a sentinel
change after it. The sentinel follows only once the change under test has
arrived and gone quiet; in one debounce with it, a wrong refresh would hide
inside the sentinel's.
Snapshot tests (pytest-textual-snapshot) keep the expected screens as SVGs
in `tests/__snapshots__/`. After a deliberate change to what a screen
shows, rewrite them with `uv run pytest --snapshot-update` and review the
changed SVGs in the pull request like code: open them in a browser, or
`rsvg-convert -w 1400 x.svg -o x.png`. A failed run writes
`snapshot_report.html` with the differences. Snapshots run the app with
`App.run()`, where Textual starts tasks eagerly: a worker on the fake can
finish before `run_worker` returns, which `run_test()` never shows.

Tests never touch your real chezmoi source or home directory: they build
scratch ones and pass them to chezmoi with `--source`, `--destination` and
`--config` (see AGENTS.md, "Live chezmoi: rules"). `tests/isolation.py`
refuses a chezmoi, git or Python that a test starts with your own `HOME` or git
settings, and fails the test. `monkeypatch.undo()` is the usual cause, since it
undoes the `scratch` fixture's environment too: drop a patch early with
`pytest.MonkeyPatch.context()` instead. The tests that run
chezmoi need chezmoi 2.60 or later on `PATH` and skip without it; CI runs
them against 2.60.0, the oldest supported. The parsers' recorded output is in
`tests/fixtures/chezmoi/`, whose README says how to record it again.

`tests/test_skill.py` holds the agent skill, `skills/cheztui/SKILL.md`, to
the CLI: every `cheztui` line in its `sh` blocks must parse, and its flow
runs end to end. A change to a command or flag updates the skill, or that
test fails.

## Roadmap and decisions

Planned work and ideas are [GitHub issues](https://github.com/johnfoland/cheztui/issues),
grouped into [milestones](https://github.com/johnfoland/cheztui/milestones)
v0.1 to v0.5. Look there before starting something, and open one for anything
you won't finish now. Settled design questions are in
[docs/decisions.md](docs/decisions.md). Coding agents also follow
[AGENTS.md](AGENTS.md).

Work on a branch and open a pull request; `master` only takes squash merges,
and only once the **CI passed** check is green. That check needs lint (ruff
and ty), the tests on Linux with Python 3.11 and 3.15 (the oldest and newest
supported), and a packaging check that installs the built wheel and sdist
and runs `cheztui`. CI has no macOS job, so on a Mac, run `make check` before
you push. The matrix is decided in `[repokit.ci]` in `.agents/repokit.toml`;
a PR that only touches files none of them read (`docs/`, the agent
instructions, this file; the `SKIP` list in `ci.yml`) skips those and passes. PR titles must be Conventional Commits. Dependabot opens grouped update PRs
weekly (`ci(deps)`, `build(deps)`), which don't trigger a release on their
own.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/). The
version and changelog are generated from them:

- `feat: …` → minor bump
- `fix: …`, `perf: …` → patch bump
- `feat!: …` or a `BREAKING CHANGE:` footer → major bump (minor while < 1.0)
- `docs:`, `refactor:`, `test:`, `ci:`, `build:`, `chore:` → no release on their own, and not listed in the changelog

Pull request titles are checked for this format in CI.

## Releasing

Releases are automated with [release-please](https://github.com/googleapis/release-please):

1. Merge conventional commits to `master`.
2. release-please opens or updates a **release PR** that bumps the version
   (in `pyproject.toml`, `uv.lock`, `src/cheztui/__init__.py` and
   `.claude-plugin/plugin.json`) and adds a section to `CHANGELOG.md`. The
   first `feat` releases 0.1.0.
3. Merging that PR tags `vX.Y.Z` and creates the GitHub release. The
   `publish` job then builds the package and uploads it to PyPI, and the
   `formula` workflow writes the Homebrew formula, pushes it to
   [johnfoland/homebrew-tap](https://github.com/johnfoland/homebrew-tap), and
   installs it from there on macOS to check it.

Don't edit versions or `CHANGELOG.md` by hand. To force a specific version,
add a `Release-As: 1.0.0` footer to a commit.

### One-time setup

- **PyPI trusted publishing:** on pypi.org, add a pending publisher for
  project `cheztui`: owner `johnfoland`, repo `cheztui`, workflow
  `release.yml`, environment `pypi`.
- **GitHub environment:** create an environment named `pypi` in the repo
  settings. Optionally require approval there.
- **Homebrew tap:** the `TAP_TOKEN` repository secret, a fine-grained
  personal access token for `johnfoland/homebrew-tap` only, with **Contents**
  read/write.
- **Release PRs:** release-please needs the `RELEASE_PLEASE_TOKEN` secret to
  open them. The built-in `GITHUB_TOKEN` can't when the repository forbids
  Actions from creating pull requests, and a PR it opens waits for a
  maintainer to approve its CI run ("action required"). The secret is a
  fine-grained personal access token for this repo only, with **Contents**
  and **Pull requests** read/write. Release PRs are then opened under your
  name and CI runs on them by itself. Renew the token before it expires; if
  it lapses, release-please fails until you replace it or delete the secret.
- **Branch protection:** `master` requires **CI passed** and
  **conventional commit titles**, admins included.

### Homebrew

The formula is `Formula/cheztui.rb` in
[johnfoland/homebrew-tap](https://github.com/johnfoland/homebrew-tap), written by
`scripts/formula.py`: don't edit it in the tap, change the script's template.
It builds from the PyPI sdist, depends on `chezmoi`, and has a `resource` for
each runtime dependency at the version the release's `uv.lock` pins. It also
needs Rust at build time, since watchfiles builds from its sdist (DEC-12). To
redo a version's formula, run the **Formula** workflow by hand with that
version.
Locally, point `--root` at a checkout of its tag, which the lock comes from:
`uv run --script scripts/formula.py X.Y.Z --root ../cheztui-vX.Y.Z > cheztui.rb`.
