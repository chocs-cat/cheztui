# cheztui — project spec

> *chez toi*: "at your place." A clean, fast TUI for [chezmoi](https://www.chezmoi.io/).

This is the design: what other code, stored data and users rely on, and the
choices with real trade-offs. Wording, layout and internal structure are
recorded by the code and its tests. [decisions.md](decisions.md) says why.

## 1. What it is

cheztui is a terminal UI and CLI for managing dotfiles with chezmoi. It answers
the questions chezmoi's CLI makes awkward: *what drifted, which side changed,
and what is the right fix* — and makes the fix one keypress, with a preview.

It also replaces the `chezmoi-edit` agent skill with `cheztui edit`, a
scripted, assertion-checked edit command for agents and scripts. The repo
ships a skill that teaches agents to drive `cheztui edit`, as corral ships
`skills/corral`.

### Goals

- A very clean, efficient interface: one screen layout, few keys, no nested
  menus, and only information about the selected row.
- cheztui previews every write before running it.
- After a write, cheztui shows the result, including the commit chezmoi made.
- Expose the parts of chezmoi that are hard to see from the CLI: drift
  direction, script state, template data, externals, ignore rules, what a new
  machine would get.
- An agent-facing CLI (`--json`) that covers everything an agent needs,
  including safe edits, so the `chezmoi-edit` skill can be retired.

### Non-goals

- Replacing chezmoi. cheztui shells out to the `chezmoi` binary for every
  read and write; it never parses or writes the source state format itself,
  except where noted (chezmoi's own special files, §5 *Special files*).
- A git client. Repo features are read-mostly.
- Windows support.

## 2. Stack and shipping

Same shape as corral and tack.

| Item | Choice |
|---|---|
| Language | Python ≥ 3.11 |
| TUI | Textual (`>=8,<9`) |
| CLI | argparse, `--json` on every read command |
| Config | TOML via tomlkit, `~/.config/cheztui/config.toml` |
| Watching | watchfiles |
| Build | hatchling, uv, `uv.lock` |
| Checks | pytest + pytest-asyncio + pytest-textual-snapshot + pytest-xdist, ruff (corral's rule set), ty |
| Repo | `johnfoland/cheztui`, default branch `master`, MIT |
| Releases | release-please, Conventional Commits, CI-gated `master` |
| Distribution | PyPI, Homebrew `johnfoland/tap/cheztui` (`depends_on "chezmoi"`, and `"rust" => :build` for watchfiles, DEC-12), Claude plugin manifest (`.claude-plugin/`) |
| Platforms | macOS and Linux |
| Requires | chezmoi ≥ 2.60, checked once per run; below it the CLI exits 3 and the TUI shows the error. A version string that isn't `vX.Y.Z` (a development build prints `dev`) passes (DEC-21) |

The logo is `docs/logo-light.svg` and `docs/logo-dark.svg`.

Repo layout follows corral: `AGENTS.md` (+ `CLAUDE.md` importing it),
`docs/decisions.md`, roadmap in GitHub Issues, `skills/cheztui/SKILL.md`.

## 3. Design principles

1. **Drift first.** The app opens on the Drift view. When nothing has
   drifted, the Drift view shows one line: `✓ in sync`.
2. **One layout everywhere.** Header · view tabs · list (left) · detail
   (right) · log line · key bar. Every view fills the same frame.
3. **Single-key actions.** Single-letter actions on the selected row. The key
   bar shows only keys that work *right now* in *this* view. `:` opens a
   command palette for everything else; `?` shows full help.
4. **Preview, then one key.** Any write opens a compact preview modal; Enter
   confirms, Esc cancels.
5. **Show the result.** After a write, the log line shows the outcome, the
   commit, and whether chezmoi pushed it.
6. **Fast.** Reads are async and cached; the UI never blocks on chezmoi.
   Long operations show progress in the log line and can be cancelled.
7. **Quiet.** No emoji, no banners. Each status has a glyph and a colour,
   so the UI works without colour.

## 4. Screen layout

Every view fills one frame: a header, the view tabs, the list (left) and the
detail (right), a log line and a key bar. Views keep their numbers as they
arrive: `1 Drift`, `2 Files`, `3 Scripts`, `4 Data`, `5 Externals`,
`6 Adopt`, `7 Secrets`, `8 Health`, `9 Repo`, `0 Preview`. Only views that
exist show a tab; a missing view's number does nothing (DEC-20).

**Frame details** (DEC-33):

- **Header.** The source path, a verify badge, the branch with
  ahead/behind, whether the source tree is clean, and `DRY RUN` under `-n`.
  The badge comes from the Drift data, not a separate `chezmoi verify` run.
  Ahead/behind compares `HEAD` with `@{u}` as last fetched; cheztui fetches
  only from the Repo view.
- **Tab label.** A view with items needing attention shows their count.
- **Panes.** List and detail side by side, or stacked below
  `ui.narrow_breakpoint` columns (default 100).
- **Key bar.** Only keys that work now (DEC-3); help and the palette have the
  rest.
- **Log line.** The last result, error or cancellation, or what is running.
  An error's message is the one the CLI would print (§7). The refresh after a
  write and a watch refresh leave the line alone unless they fail or are
  cancelled (DEC-37).
- **List.** `/` filters by a case-insensitive substring of the displayed
  target. The selection is a set of targets that survives filtering and
  refreshes; actions take only the selected rows on screen, so never one the
  filter or a collapsed directory hides (DEC-48).

## 5. Global behaviour

### Keys (global)

`tui/keys.py` declares every key once; the bindings, the key bar, help and the
palette are generated from it. Views must leave the global keys alone: `1`–`9`
and `0` switch view, `j`/`k` move, `J`/`K` scroll the detail, `/` filters,
`space` selects, `g` refreshes, `:` opens the palette, `l` the session log,
`R` reveals masked values (DEC-22), `,` opens settings, `?` help, and `q`
quits.

**Reads in the TUI** (DEC-33). Reads are concurrent, and a new read cancels
one still running. `esc` cancels a read and keeps the earlier data; a failed
read clears the data it feeds. Its diagnostic is masked with the line-level
rules and no `never_mask` exemption before anything shows or stores it
(DEC-30).

**Help, palette, session log.** The palette lists what works right now; help
lists every key. The session log holds every result, error and cancellation of
the session, with each error's whole masked diagnostic, in memory only: it is
never written to disk. An error is logged when it is shown, so a later
cancellation can't lose it (#31).

### Write flow

Every write (apply, re-add, add, merge, forget, destroy, chattr, ignore,
state reset, external refresh, edit, update) goes through one path (DEC-8):

1. **Pre-flight.** When chezmoi auto-commits (`git.autoCommit` or
   `git.autoPush` is on in `chezmoi dump-config --format=json`, DEC-23), the
   source tree must be clean; a dirty one blocks the write and lists the
   stray files. When it doesn't auto-commit, the stray files are a warning.
   The pre-flight runs before the preview's dry run, because chezmoi
   auto-commits a dirty tree even on a `--dry-run` of a command that writes
   the source. A preview that had to wait for another chezmoi write (§10)
   starts over from the pre-flight, so an edit made during the wait blocks it
   instead of being committed.
2. **Preview modal.** The exact command, the targets, and a masked dry-run
   result per target. Apply, forget and destroy run with `--force`, in the dry
   run and for real: the modal is the confirmation, and without `--force`
   chezmoi stops to ask, which fails under `--no-tty` (DEC-16).
3. **Confirm.** Enter runs; Esc cancels. A destroy also has to be typed
   (*Destroy* below).
4. **Result.** The outcome, the commit chezmoi made (the source repo's `HEAD`
   before and after), and the push state: `pushed` when `@{u}` contains the
   commit, `not pushed` otherwise, and `not committed` when the change is
   waiting in the source tree (DEC-19). Views refresh.

**Interactive writes** (edit and merge) hand off to the user's editor or
merge tool, so they skip steps 2 and 3 (DEC-4).

A read in progress can be cancelled; a write can't, since chezmoi may have
committed part-way. The one way out is a second Ctrl-C in `cheztui edit` and
`add` (*Ctrl-C and the terminal* below). Quitting the TUI while a write runs waits for it: the log
line says so until the write ends, then cheztui quits and prints the write's
result, with any masked diagnostic, to the terminal (stderr). Global
`--dry-run` (`-n`) passes `-n` to every chezmoi call.

**Ctrl-C and the terminal** (`cheztui edit` and `add`, DEC-55). A terminal
sends Ctrl-C to every process of a command, so chezmoi, its git and their hooks
would get it too, and stop half done. From the first check of a confirmed write
until its result is verified, cheztui therefore runs its processes without the
terminal, in a session of their own:

- The first Ctrl-C stops nothing. cheztui says on stderr that it is waiting for
  the write and that a second one stops it, then reports the result and exits
  as usual.
- The second is the way out of a stuck chezmoi. It ends chezmoi and what it
  started, and the error says whether chezmoi had committed and pushed, which
  files are uncommitted, and that the target may not match its source. Before
  the command it is a refusal, since nothing was written; during the
  verification the error says the write had finished.
- A stopped chezmoi can't remove its decrypted copy of an encrypted file.
  cheztui empties the copy that `chezmoi edit` gave `_editor` (§8), and leaves
  the empty file and its directory, which chezmoi made. A copy it can't reach,
  such as gpg's own, is named in the error. The write doesn't get a `TMPDIR` of
  cheztui's instead: hooks and what they leave running would inherit a
  directory that then goes away, and a template that reads `TMPDIR` would
  render it.
- Nothing in the write can ask for a passphrase or a password in the terminal.
  A commit that must be signed with a locked key, or a push that must log in,
  fails at once instead of waiting, and so does decrypting a file with a key
  that is still locked. For signing and pushing, the error says that git
  couldn't sign or log in, that the key or password has to be in an agent or a
  credential helper first, and what is committed. `GPG_TTY` is set to a path
  that can't be opened, because gpg's prompt would otherwise open the terminal
  it names. A prompt in a window of its own still works, and cheztui waits for
  it.
- Ctrl-C before the write, while it is being prepared or while `--ops -` waits
  for its input, ends the command with nothing written (exit 130).
- Once the write has started, its result alone decides the exit code, never
  Ctrl-C. One while the result is printed stops nothing, and cheztui says so. A
  second one gives up on output that nobody reads: exit 1, with the result's
  line on stderr. Output that can't be printed for another reason, such as a
  closed pipe, ends the same way.
- Killing cheztui doesn't stop the write. A SIGTERM to cheztui or its process
  group, or closing the terminal, ends cheztui only: chezmoi goes on in its own
  session, with nobody to report the result. It normally finishes and commits,
  but nobody reads its output any more, so what still prints can fail: a git
  hook that prints makes the commit fail, and the change stays in the source
  tree, uncommitted. A stuck chezmoi stays behind and has to be ended by hand,
  and an edit's temporary directory (§8) isn't deleted.

**Preparation and execution** (`ops.py`, DEC-27). A prepared plan is data,
not authorization to bypass pre-flight later.

- A blocked plan contains no dry-run output: no writing chezmoi command has
  run. A read or git failure while preparing is an error; it never means
  "clean". A failed preview blocks execution.
- Execution repeats the pre-flight before each command group. A newly dirty
  tree with auto-commit on blocks the remaining commands; a changed source,
  destination or working tree requires a new plan. This does not lock out
  external edits between the check and the command.
- Once a write is confirmed, nothing waits for another chezmoi write (§10)
  until the command has run: a check that finds the state locked refuses the
  command. Add, re-add, edit with apply, forget and destroy start with such a
  check (`source-path`), because chezmoi changes the source, and for destroy
  the destination, before it takes the lock: refused there, it leaves the
  change half done and uncommitted. Setting `exact` on a directory that holds a
  pipe, a socket or a device starts with it too, because chezmoi is asked about
  those with an `add --dry-run`, which commits whatever is uncommitted once it
  has the lock. The check comes before the pre-flight and every other check,
  since chezmoi waits up to a second for the lock and what was checked before a
  wait may have changed in it. A write that starts between the check and the
  command, or while the editor is open, can still leave a change half done.
- `HEAD` is read immediately before and after each command, even a failed
  one. A commit is reported only when the SHA changed (an unborn `HEAD`
  becoming a commit included).
- A batch stops at the first failure or refusal, names the commands left
  unrun, and keeps the earlier results; there is no rollback. When a command
  ran but its result can't be read, the report says so rather than claiming
  nothing changed.
- cheztui serializes its own writes. Cancelling a task must not kill a started
  write or abandon its result collection. The front end refreshes after every
  execution attempt.

**Drift command plans** (DEC-28). Commands always name their targets: an
empty target list never becomes an unscoped chezmoi call.

| Action | Execution arguments after the global flags |
|---|---|
| apply | `apply --force --recursive=false <targets…>` |
| re-add | `re-add --recursive=false <targets…>` |
| forget | `forget --force <targets…>` |
| destroy | `destroy --force <targets…>` |
| attributes | `chattr -- <modifiers> <targets…>` |
| add (§6 Adopt) | `add <flags> <targets…>`, with `--recursive=false` when `--follow` is one |
| interactive edit | `edit --apply <target>` |
| edit the source only | `edit --apply=false --watch=false <target>` |
| interactive merge | `merge <targets…>` |

- Apply is non-recursive so ticking a directory cannot apply unticked
  children. Forgetting or destroying a directory takes its managed descendants
  too, so the preview includes them. An external under a forgotten directory
  stays managed, so the preview lists it as left out, an archive or repo as one
  entry rather than file by file. A managed entry inside it with a source of
  its own is forgotten, so it is listed like any other descendant.
- Eligibility comes from chezmoi metadata, never decoded source prefixes
  (DEC-13, DEC-15). Re-add takes existing regular files with a source, not
  templates, scripts or externals. Merge takes regular files on both sides,
  with a source. Edit takes a file or symlink with a source. Forget takes
  anything with a source but an external. A row an action can't take stays
  visible, with the reason.
- A selection's default fixes run grouped: apply, re-add, then merge, each in
  Drift order, under one preview. The merges run suspended afterwards, with
  their own pre-flight.
- Each target is previewed separately, masked as that target requires, and
  executed in one chezmoi call per group. Splitting a combined diff into
  targets would be a guess, and masking depends on the target.
- A template's source is read through chezmoi (`execute-template` with
  `include`, which doesn't render it). Rendered text and decrypted bodies stay
  in memory.

**Destroy** (DEC-44) deletes the target from the destination, the source and
chezmoi's state. Other machines keep their copy, and the preview says so. It
is confirmed by typing `destroy`, not by `enter` alone.

- `chezmoi destroy` on a directory deletes everything in it, and its dry run
  doesn't show the files chezmoi doesn't manage. So a directory holding
  anything unmanaged (ignored files included) or an external is refused,
  naming what is in the way. The check runs when the plan is prepared and
  again just before the command.
- What counts is what is on disk now, whatever the entry's type: a file or
  symlink entry whose target has become a directory is checked the same way.
  So is a script, which has no target: destroying it deletes whatever file is
  at its path, so one that is there refuses it.
- Symlinks aren't followed: destroying a symlink leaves what it points at, and
  an entry reached through a symlink below the destination is refused.
- The preview also names what goes with a directory's source and isn't an entry
  on this machine: ignored files and special files.
- An external, or an entry with no source, can't be destroyed.

**Special files** (DEC-43). chezmoi has no command that edits
`.chezmoiignore`, `.chezmoiremove`, `.chezmoiexternal.*` or its other special
files, so cheztui writes them in the source itself, on the same write path:

- The source root is what `chezmoi source-path` prints, so `.chezmoiroot` is
  honoured.
- When chezmoi auto-commits (DEC-23), cheztui commits that one file through
  `chezmoi git`, with the message chezmoi would write
  (`chezmoi generate git-commit-message`), and pushes it when `git.autoPush`
  is on. Neither the commit nor its message takes in another file, one staged
  in the meantime included. Otherwise the change waits in the source tree, and
  the result says so. A failed commit or push says what is committed and what
  is not.
- After the write and before the commit, chezmoi must still be able to read
  its source: one bad pattern, or a remove rule that matches a managed entry,
  makes every chezmoi command fail. If it can't, a rule cheztui wrote is taken
  back out, restoring the file's exact bytes; an edit made in the user's
  editor is kept, uncommitted, and the error says why.
- The check is `chezmoi managed`, so it doesn't find what that doesn't read: a
  broken config template (only `chezmoi init` reads it), a script that won't
  render, or an external with no URL.
- Editing one is an interactive write (DEC-4), in the editor `chezmoi edit`
  would open. A symlink isn't edited, since git keeps the link and not what
  it points at. If the editor fails, nothing is committed. Adding or removing
  a rule is previewed as a diff of the file. Under `-n` cheztui writes and
  commits nothing.
- An uncommitted change to a special file doesn't block editing that same file
  when it is the only one in the source tree, so a broken edit can be put
  right (DEC-51). The commit takes the file as the editor leaves it, the
  earlier change included. Every other write is still blocked.
- **Rules.** A rule cheztui adds matches that one path, whatever characters it
  holds; a path that can't be written so (one with a line break) is refused. An
  ignore rule for a directory also takes everything in it: `dir/**`, which
  unlike `dir` takes an external inside it. A remove rule names the directory
  alone, which already deletes all of it (DEC-53). Rules go at the end of the
  source root's file, which is created if missing, or of its `.tmpl` form when
  only that is there; a symlink is refused. If the file is no longer what was previewed,
  nothing is written. Rules added together are written, and taken back out,
  together. If chezmoi still manages the path once an ignore rule is in (a
  `!` rule wins over it, for one), the rule is taken back out and the error
  says so. So is a remove rule when `chezmoi managed --include=remove` doesn't
  list its target, an ignore rule or a `!` rule winning over it, or lists
  another path it didn't list before. Those checks see this machine alone. So a
  file whose last template action trims what follows it (`{{ end -}}`) takes no
  rule, pointing at editing the file: the rule would be joined to the line
  before it, perhaps only on a machine where another branch renders, changing
  both.
- **Removing a rule.** A rule is removed only when it is in effect once and
  exactly one line of its file is that rule as rendered; one a template
  computes, or that is there twice, is refused, pointing at editing the file. So
  is one next to an action that trims the line break on its side (`-}}` before
  it, `{{-` after it) when, without it, two other rules could be joined on some
  machine, one sharing its line with an action, and any in a file with a
  `chezmoi:template:` directive, which can change what an action looks like. The
  file must then render to the same rules less that one, and
  chezmoi must still read its source; otherwise the file's exact bytes are put
  back. Rules removed together from one file are one write and one commit;
  each file has its own.

**Interactive dry runs** (DEC-29). `-n` never launches an editor or merge
tool: chezmoi's `edit --apply --dry-run` still edits the source. The result
names the command that would run.

**Diagnostics** (DEC-30). Command output is masked before it enters a plan, a
result, an error a front end sees, or the session log. Output that can't be
assigned to one target is masked whole when any affected target needs whole
masking, or when preparation failed before that was known; otherwise it gets
the line-level rules with no `never_mask` exemption. The short error is the
last stderr line, masked the same way, or `chezmoi <action> exited <code>`
when stderr is empty. Revealing in the TUI never changes stored diagnostics.

### Refresh

cheztui watches the source directory and the managed targets, and refreshes
when one changes; `g` refreshes by hand, and every write refreshes after it.

**Watching in the TUI** (DEC-37):

- **What is watched.** The source dir, recursively, and the parent dir of
  each managed target, not recursively.
- **Which events count.** A change under the source dir outside `.git`, or to
  a managed target itself, not a sibling. Paths are compared resolved, since
  macOS reports resolved ones, but never through a target that is itself a
  symlink.
- **Debounce.** A refresh is due `refresh.debounce_ms` after the last event
  that counts.
- **A watch refresh** is the read `g` runs, without touching the log line
  unless it fails or is cancelled. It never cancels a read: it waits for one
  to end. `esc` on that read drops it.
- **cheztui's own writes.** Watching is paused from the start of execution
  until the write's own refresh ends, however it ends. A refresh that falls
  due during a preview waits, and runs if the write never executes.
- **The watch set.** Re-read with every refresh; the watcher restarts when it
  changes, and keeps its set when the read fails.
- **Settings.** `refresh.*` take effect at once; `refresh.watch = false`
  leaves `g` and the refresh after a write.
- **Failure.** A watcher that fails stops and says so; the next successful
  read starts it again.

### Secrets

The TUI masks secret-looking values in every diff and rendered body it
displays (DEC-10, DEC-17). A masked value prints as `********`, whatever its
length. `R` reveals for the current detail view only; moving away re-masks.
Nothing decrypted is ever written to disk, the session log, or `--json` output
unless the CLI is given `--reveal`.

**Detection rules** (`secrets.py`, which holds the exact patterns):

- **Whole.** A body is masked whole when its target is encrypted, matches
  `always_mask`, or is a template whose source calls a password-manager
  function: a rendered line can't be mapped back to the call. A source with a
  `chezmoi:modify-template` line counts as a template here, though chezmoi
  doesn't list it as one.
- **Line level** (the TUI only). The values of keys matching
  `secrets.mask_patterns`, and, when `secrets.token_formats` is on, common
  token formats whatever their key (GitHub, `sk-…`, AWS access keys, Slack)
  and the inside of PEM private-key blocks.
- **`never_mask`** turns off only the line-level rules, for files where they
  misfire. `always_mask` wins over it (DEC-26).
- **The CLI.** `cheztui edit` and `cheztui add` mask their diff only for
  encrypted targets and `always_mask` files; other sources are plain text the
  agent already read (DEC-17).
- **Diffs.** Only hunk lines are masked, keeping their first character; a
  hunk's extent comes from the counts in its `@@` line. Everything that reads
  or writes a diff ends lines at `\n` alone, as git does: splitting at `\r`, a
  form feed or another line-break character would push the rest of the line
  outside the hunk, unmasked (#27, #55).
- **Globs** (`never_mask`, `always_mask`) match the target's absolute path,
  case-sensitively. A leading `~/` is the destination directory (DEC-26), and
  a pattern that starts with neither `~/` nor `/` is relative to it. `*` and
  `?` don't match `/`; `**` as a whole path segment matches zero or more
  segments.

### External editor and pager

- `e` suspends the TUI and runs `chezmoi edit --apply <target>` with the
  user's `$VISUAL`/`$EDITOR`, then resumes and shows the result.
- `d` suspends and runs `chezmoi diff <target>` with the user's configured
  diff pager.

## 6. Views

Each view lists: purpose · list rows · detail pane · keys · chezmoi calls.

### 1 · Drift

The home view. Everything where actual state ≠ target state, or a script
would run.

- **Rows** come from `chezmoi status`, joined with `chezmoi managed` for
  source paths. A row whose second status column is blank isn't drift. Each
  row gets a **direction** (DEC-14):
  - `you→`: the target changed since chezmoi last wrote it (you edited the
    file), and the source didn't.
  - `src→`: only the source changed (pull, edit).
  - `both`: both changed.
  - `run`: a script will run on next apply.

  A second column `R` is `run`; a blank first column is `src→`. `chezmoi
  status` prints `MM` for both `you→` and `both`, so any other row is `you→`
  when its target state matches what chezmoi recorded when it last wrote the
  entry, and `both` otherwise. What is compared depends on the entry's type:
  - a file: the sha256 of its contents (from `chezmoi dump`, or `chezmoi cat`
    when `dump` replaced bytes that aren't UTF-8, #11) with the recorded
    `contentsSHA256`;
  - a symlink: the sha256 of its link target with the same;
  - a directory: its permission bits with the recorded mode's;
  - no recorded state, a different recorded type, or no target-state entry:
    `both`.

  Contents are hashed in memory and dropped. With no status rows, nothing else
  is read.
- **Default fix**, run by `enter`: the first line that matches (DEC-14).

  | Row | Default fix |
  |---|---|
  | `run` | apply (runs the script) |
  | `src→` | apply |
  | target deleted (first column `D`) | apply (restores it; `x` forgets it instead) |
  | `you→` or `both`, a directory, a symlink, or no target-state entry | apply, warning that it overwrites your change (`chezmoi merge` needs a file on both sides) |
  | `you→`, a template | merge (`chezmoi re-add` skips templates) |
  | `you→` | re-add |
  | `both` | merge |

- **Row tags:** `tmpl`, `enc`, `exec`, `link`, `ext`, `dir`, always in that
  order, from `chezmoi managed`'s `--include` and `--exclude` lists and the
  types and permissions in `chezmoi dump`; never from source filename prefixes
  (DEC-13, DEC-15). `tmpl` is on every entry chezmoi counts as a template, a
  script, a symlink or a `modify_` file included. It doesn't count a `modify_`
  file that is one only through its `chezmoi:modify-template` line; masking
  finds that line in the source (§5 *Secrets*).
- **Sort:** `both` first, then `you→`, `src→`, `run`; within each, by absolute
  target path in code-point order.
- **Keys:** `enter` default fix · `a` apply · `r` re-add · `m` merge · `M`
  merge the selection · `e` edit source · `d` full diff · `t` rendered
  template · `x` forget · `A` apply all. `a`, `r`, `x`, `M` and `enter` act on
  the selection; `e`, `m`, `d` and `t` on the current row.
- **Apply all** (`A`): the preview lists every drift row. `src→` and `run`
  rows start ticked; `you→` and `both` rows start unticked and marked as
  overwriting your change. A row whose apply deletes the target (second column
  `D`: a remove rule, or an extra file in an exact directory) also starts
  unticked, marked as deleting it (DEC-16).

**Rows and detail in the TUI** (DEC-34):

- **Row** and **Detail head.** A row shows its direction, status columns,
  target and tags. The detail adds the source, the direction in words, the
  default fix, and whether that fix overwrites your change.
- **Body.** chezmoi's built-in diff of the target, or with `t` a template's
  rendered output. Both are masked with the classification a write preview
  uses.
- **Detail reads.** Bodies are cached until the next refresh (DEC-6), and tied
  to the row as that refresh read it. A failed read is logged, isn't cached,
  and leaves the log line alone.
- **Reveal** (`R`) re-reads the body unmasked. Revealed text lives only in the
  pane: it is never cached, logged, or shown in a preview.
- **`ui.diff_context`** cuts chezmoi's three lines of context, after masking,
  in every diff the TUI shows; 3 or more shows the diff as it is. The CLI's
  diffs keep three lines.

**Actions in the TUI:**

- **Keys.** A key works, and shows, when `ops.eligibility` admits at least one
  row it would take. While a write is prepared or runs, no action key works,
  nor `g`.
- **Prepare.** `esc` cancels a preparation; nothing writes before
  confirmation.
- **The preview modal** opens for every plan that isn't all interactive, for
  apply-all even with nothing ticked yet, and for any blocked plan, so the
  stray files are always shown. It also opens when every row was left out
  (a target changed after the key was pressed), to give the reasons; `enter`
  then does nothing. Only `enter` runs the plan.
- **Interactive plans** (`e`, `m`, `M`, and `enter` when every fix is merge)
  open no modal unless blocked (DEC-4).
- **Running.** `esc` doesn't cancel a write, and `q` waits for it to finish (§5).
- **Result.** Every command's result is logged, in order, with the commands
  left unrun; the log line uses the result lines of §8 *Output*, from the same
  code. After every execution the selection is cleared and the view
  refreshes.
- **`d`** is a read: no pre-flight, and it runs under `-n`.

### 2 · Files

Every managed entry, as a collapsible tree of targets, and the one place to do
anything to any of them (DEC-42).

- **Rows:** `chezmoi managed --format=json --path-style=all`, tree-shaped,
  scripts and externals included, with the Drift view's direction and tags on
  drifted rows. A collapsed directory shows that something in it has drifted.
  An entry a remove rule deletes is marked as such.
- **Special files:** `.chezmoiignore`, `.chezmoiremove`, `.chezmoiexternal.*`,
  `.chezmoiexternals/`, `.chezmoidata.*`, `.chezmoidata/`,
  `.chezmoitemplates/`, `.chezmoiscripts/`, `.chezmoiversion` and the config
  template are in a `chezmoi` group at the top, found by name under the source
  root (with none, there is no group). They can be viewed, masked like any
  other body with the globs matching the file's own path, and edited with `e`
  (§5 *Special files*), nothing else: they can't be selected. That still works
  when chezmoi can't read its source because one is broken: the group stays,
  with the error under it.
- **Detail:** target and source paths, attributes, size, the last commit
  touching the source file, and the drift detail for a drifted row; the body
  is the diff when drifted, the target state's contents otherwise, masked as
  Drift's is, with `R` to reveal.
- **Drift's actions** work here with the same keys, eligibility, preview and
  selection rules: `enter` default fix · `a` apply · `r` re-add · `m`/`M`
  merge · `e` edit · `d` full diff · `t` rendered template · `x` forget. Apply
  all stays in Drift. An entry that hasn't drifted has nothing to fix, apply,
  re-add or merge, so those leave it out as in sync (DEC-48).
- **Its own actions:** `v` view the contents (`chezmoi cat`) · `c` attributes ·
  `X` destroy (§5 *Destroy*) · `i` ignore · `o` edit the source without
  applying (`chezmoi edit <target>`, palette only). `space` stays the global
  select.
- **Attributes** (`c`) opens a picker filled with the current state, offering
  only what the entry's type takes, and encryption only when chezmoi has it
  configured. It changes attributes, never what an entry is (DEC-49): a file
  takes `private`, `readonly`, `executable`, `empty`, `template`, `encrypted`
  and `create`; a directory `private`, `readonly` and `exact`; a symlink
  `template`; a script `once` or `onchange`, and `before` or `after`.
  - What chezmoi's metadata doesn't report (`exact`, `empty`, `create`, …)
    comes from `chezmoi chattr --dry-run`, never from source names (DEC-15).
    Setting an attribute prints nothing when the entry already has it, and
    also when the entry can't take it; only then does removing it print
    nothing too. Those dry runs come after the pre-flight, like a preview's.
    Whether an entry is encrypted comes from the metadata, and of an
    `encrypted` dry run only the exit code is kept: its output is contents.
  - An external, an entry with no source and one a rule removes are left out,
    with the reason. So is a template script: whatever `chattr` changes on
    one, it also drops the `.tmpl` (DEC-50).
  - `exact` isn't offered while a directory it would be set on directly holds a
    pipe, a socket or a device chezmoi doesn't ignore: every later
    `chezmoi status` and `apply` would fail on it. Only that directory becomes
    exact, so what is deeper doesn't matter. The preview leaves such a directory
    out with the reason, and it is checked again just before the command.
  - It acts on the selection, like Drift's actions. It offers what every
    entry it takes can have; an attribute only some of them have shows as
    mixed, and stays as it is on each unless the user sets it. With nothing
    changed, `enter` does nothing.
  - Only the source changes; the target follows on the next apply. The preview
    says when that apply would delete files (`exact` on a directory, `empty`
    removed from an empty file), and that removing `encrypted` puts the
    contents in the repo in clear text.
- **Ignore** (`i`) adds a rule to `.chezmoiignore` (§5 *Rules*) for each entry
  it takes. chezmoi then leaves the target alone; the target and its source
  both stay, and the preview says so. A directory goes with everything in it,
  which the preview names. It takes any managed entry, externals and scripts
  included, but one whose name holds a line break.

### 3 · Scripts

The script ledger: every `run_` script and whether it will run.

- **Rows:** scripts from `chezmoi managed --include=scripts --format=json`,
  joined with `chezmoi state dump --format=json` (`scriptState` for
  `run_once_`, `entryState` for `run_onchange_`). Columns: type
  (`always`/`once`/`onchange`), phase (`before`/`after`), last run time,
  will-run-next-apply flag (from `status` `R`).
- **Detail:** rendered script (`chezmoi cat`), stored hash vs current hash,
  last-run timestamp.
- **Keys:** `enter`/`v` view · `e` edit · `u` reset state so the script runs
  on next apply (`chezmoi state delete --bucket=… --key=…`; preview shows
  the bucket and key) · `U` reset all once-scripts (typed confirmation) ·
  `!` run now (applies just that script).

### 4 · Data & Templates

The template workbench.

- **Sub-tabs** (`[`/`]`): **Data** · **Templates** · **Config**.
- **Data:** `chezmoi data --format=json` as a collapsible tree; values from
  `.chezmoidata` files marked with their source file. `y` copies the template
  expression for the selected key (`{{ .chezmoi.os }}`).
- **Templates:** every `.tmpl` source plus `.chezmoitemplates/` partials.
  Detail shows source on top, rendered output below
  (`chezmoi execute-template --file`), re-rendered live when the file
  changes. `p` opens a scratch prompt to evaluate any template expression.
- **Machine overrides:** `o` opens an override panel to render as another
  machine: override `.chezmoi.os`, `.chezmoi.hostname`, and prompt answers
  (`--init --promptString/--promptBool/--promptChoice`). Overrides are named
  profiles stored in cheztui's config; the header shows the active profile.
- **Config:** `chezmoi cat-config` (masked) and the config template if one
  exists. `e` runs `chezmoi edit-config` or `edit-config-template`.

### 5 · Externals

- **Rows:** entries from `.chezmoiexternal.*` (parsed for display via
  `chezmoi dump --format=json` of external targets where possible): target,
  type (`file`/`archive`/`git-repo`), URL, refresh period, age of cached
  copy (from chezmoi's cache dir mtime), outdated flag.
- **Detail:** full entry, including include/exclude filters and checksum.
- **Keys:** `f` refresh selected (`chezmoi apply --refresh-externals=always
  <target>`) · `F` refresh all · `e` edit the externals file.

### 6 · Adopt

Bring files under management, or decide to ignore them. Two sections:
unmanaged entries, and the ignore rules in effect.

- **Unmanaged:** `chezmoi unmanaged` under `adopt.roots` (§9), as a tree. A
  root that doesn't exist is skipped, and with none left nothing is listed.
  chezmoi lists a wholly unmanaged directory as one entry; expanding it lists
  its children from disk, less those chezmoi says are ignored (`chezmoi
  unmanaged <children…>` leaves them out). A symlink is one entry, never
  expanded. What is inside a directory a remove rule deletes isn't listed,
  though chezmoi lists it: adding it would make every chezmoi command fail
  (DEC-53). chezmoi reports an extra in an exact directory the same way, so
  while the source has a `.chezmoiremove`, what is inside such an extra isn't
  listed either.
- **Ignore rules** (DEC-45): each pattern of every `.chezmoiignore` in the
  source, as rendered on this machine, with the file it comes from. cheztui
  doesn't match patterns itself, so it doesn't list what each rule hides.
  They are listed under the unmanaged tree; with no ignore file, there is no
  section. Patterns are shown as chezmoi reads them, without comments, those starting
  with `!` included, and masked like the file's body. A file is rendered with
  `chezmoi execute-template`, where `.chezmoi.sourceFile` isn't the file's own
  path. The rules of a file that calls a password-manager function are masked
  whole. One that doesn't render shows its error in its place.
- **Detail:** for a rule, its file's own text, masked as in Files. For an entry,
  size, mode and a file's contents, read from disk and masked by the line-level
  rules and `always_mask`, whose globs match its real path too.
  Only a regular file is read, and one
  past 256 KiB isn't shown.
- **Keys**, which act on the selection as Files' do (DEC-48): `a` add (flag
  picker: template, encrypt, exact, follow, create) ·
  `i` ignore (adds a rule to `.chezmoiignore`) · `X` delete on every machine
  (adds a rule to `.chezmoiremove`) · `u` un-ignore (removes the selected
  rule).
- **Add** runs `chezmoi add` with the refusals of `cheztui add` (§8 *New
  files*), checked again just before the command: adding an entry that has
  become managed would overwrite its source. A selection is added together, in
  one commit. The preview shows chezmoi's secret warnings, and warns when a
  file matching `always_mask` would be added unencrypted, one inside a chosen
  directory or behind a followed symlink included; such a file is masked whole,
  and so is an entry chezmoi finds a secret in, or says something of that
  cheztui can't place, which a line break in a name can cause. It also names what is left out
  because it is ignored. An entry reached through a symlink below the
  destination is left out, naming the symlink: `chezmoi add` would add the
  symlink as a file and then fail to put the entry under it, leaving the source
  tree dirty.
- **Add's flags** start unset, and the picker offers those every chosen entry
  can take. A file takes `template`, `encrypt` and `create`; a directory takes
  them for the files in it, and `exact`; a symlink takes `follow` when it
  points at a regular file, and a file's flags only along with it. `encrypt`
  is offered only when chezmoi has encryption configured, and `exact` only
  when the directory's parent is managed or is the destination (DEC-52); a
  parent that is there only for an external has no source, and doesn't count.
  Nor is `exact` offered when the directory holds, at any depth, a pipe, a
  socket or a device chezmoi doesn't ignore: every later `chezmoi status` and
  `apply` would fail on it. Both are checked again just before the command.
- **Ignore** follows §5 *Rules*. The entry isn't managed to begin with, so a
  rule has no effect, and is taken back out, when `chezmoi unmanaged` still
  lists the entry or something in it.
- **Delete on every machine** (DEC-46) writes only the rule. The preview shows
  it and says that every machine deletes its copy on its next apply, a directory
  with everything in it, ignored files included, and that the repo holds none.
  Here the target becomes a drift row, deleted when it is applied. A pipe, a
  socket or a device is left out, since `chezmoi status` would fail on it, and
  so is an entry reached through a symlink below the destination. So are the
  destination itself, and an entry that is chezmoi's source, holds it or is in
  it, by the path chezmoi is given as much as by the real one: a symlink on the
  way to the source here may be the source itself on another machine (DEC-54).
  As for add, what is chosen is checked again just before the write, and an
  entry that is no longer the kind of thing previewed is refused.
- **Un-ignore** follows §5 *Removing a rule*. No target changes. The preview
  says that what the rule hid is managed or listed as unmanaged again, so the
  next apply may write it, and, for a `!` rule, that chezmoi may ignore more.
- **Reads** run when the view is first shown, and with each refresh while it
  is showing, so a slow scan never delays the other views. After a refresh it
  missed, or a cancelled read, showing the view reads again. A failed read
  shows only here, and a directory that can't be listed only on its own line.
  Either section failing leaves the other.
  The roots are not watched.

### 7 · Secrets & Encryption

- **Rows:** encrypted source files; templates that call secret functions
  (`onepassword*`, `bitwarden*`, `pass`, `keyring`, `secret*`, `vault`, …,
  found by scanning template sources); each password manager's status
  (installed, signed in/unlocked) where its CLI can report it.
- **Detail:** encrypted files show decrypted content in memory, masked;
  templates show which lines call which manager.
- **Keys:** `R` reveal · `e` edit encrypted (`chezmoi edit` handles
  decrypt/re-encrypt) · `c` toggle encryption (`chattr +encrypted/-encrypted`)
  · `k` keyring get/set (`chezmoi secret keyring`) · palette: generate an
  age key (`chezmoi age-keygen`) and show the config snippet to use it.

### 8 · Health

- **Cards:** `chezmoi doctor` parsed into pass/warn/fail/info rows;
  `chezmoi verify` result; chezmoi version vs latest.
- **Keys:** `enter` show the full doctor line · `U` upgrade chezmoi
  (`chezmoi upgrade`, or the Homebrew command when installed by brew).

### 9 · Repo

The source repository, read-mostly.

- **Rows:** recent commits (`git log` in the source dir), newest first,
  with files changed.
- **Header detail:** branch, ahead/behind (background `git fetch` on start),
  uncommitted files (these block writes; see §5).
- **Detail:** the commit's diff, by target name.
- **Keys:** `p` pull + apply (`chezmoi update`; preview runs
  `git fetch` + shows incoming commits and the apply dry-run) · `P` push
  (`chezmoi git push`) · `o` open lazygit in the source dir (suspends) ·
  `v` restore a file to the selected commit's version. cheztui reads the old
  source content with `git show <commit>:<source-path>` and writes it
  through `chezmoi edit --apply`, using the same editor entry point as
  `cheztui edit`, so the restore gets the usual preview, apply and commit.

### 0 · Preview

What a new machine would get.

- **Temp dir (always available):** run `chezmoi apply --destination
  <tmpdir> --dry-run`/`dump --format=json`, optionally with a machine
  override profile from the Data view. List shows every target that would be
  created, with scripts that would run; detail shows the rendered file
  (masked).
- **Docker** (when `docker` is on PATH and configured): `chezmoi docker run
  <image>` with the configured image list; output streams into the detail
  pane.
- **SSH** (when hosts are configured): `chezmoi ssh <host>`; same streaming
  output.
- Temp dirs are always cleaned up.

## 7. CLI

`cheztui` with no arguments opens the TUI. Every read command takes
`--json` (result on stdout, progress on stderr). Exit codes: `0` ok,
`1` some target failed / refused, `2` usage or config error, `3` chezmoi
missing or broken, or a chezmoi read failed (DEC-25), or, for `edit` and
`add`, a git read in the pre-flight failed (DEC-41). Ctrl-C before `edit` or
`add` writes anything exits `130`, with nothing on stdout (§5, DEC-55). Once
either has started its write, the exit is only `0` or `1` (§8).

With no arguments on a terminal, cheztui loads its config first; a config
error, or a `ui.theme` Textual doesn't know (`<path>: ui.theme '<name>' is
not a Textual theme`), prints `cheztui: <message>` on stderr and exits 2
without starting the TUI. The global flags reach every chezmoi call the TUI
makes, and the TUI checks the chezmoi version itself (§5, Reads in the TUI).
Without a terminal it prints the help.

Every command loads cheztui's config (§9) first, then checks the chezmoi
version (DEC-21). A config error (exit 2) or a chezmoi or git error (exit 3)
prints `cheztui: <message>` on stderr and nothing on stdout, with or without
`--json`; for a failed chezmoi or git command the message ends with its last
error line, masked as §5's diagnostics are.

| Command | Purpose |
|---|---|
| `cheztui status [--json]` | Drift rows with direction and default fix |
| `cheztui files [--json]` | Managed entries with attributes |
| `cheztui scripts [--json]` | Script ledger |
| `cheztui scripts reset <script>` | Reset run state (prompts unless `--yes`) |
| `cheztui data [--json] [--profile NAME]` | Template data |
| `cheztui render <target> [--profile NAME]` | Rendered output, masked unless `--reveal` |
| `cheztui externals [--json]` | Externals and age |
| `cheztui unmanaged [PATH…] [--json]` | Adopt candidates |
| `cheztui verify [--json]` | Pass/fail, failing targets |
| `cheztui doctor [--json]` | Parsed doctor results |
| `cheztui preview [--profile NAME] [--json]` | Temp-dir new-machine preview |
| `cheztui edit <target> --ops FILE\|- [--dry-run] [--allow-drift] [--reveal] [--json]` | Safe scripted edit (§8) |
| `cheztui add <path> [--template] [--encrypt] [--dry-run] [--reveal] [--json]` | Bring a new file under management (§8) |

Global flags: `--dry-run/-n`, `--chezmoi-config PATH`, `--source PATH`,
`--destination PATH` (DEC-19), and `--profile NAME` from v0.3. Each is
passed through to every chezmoi call, as given. They go before the command
(`cheztui -n status`), so they never clash with a command's own flags
(`edit --dry-run`).

`--json` shapes are a contract: before 1.0, fields are only added, never
renamed (DEC-19).

- `status --json`: `{"rows": [{"target", "source", "direction", "default_fix",
  "columns", "tags"}]}`. `target` is absolute; `source` is the absolute source
  path, or `null` when the entry has no source of its own: the source no
  longer has it (§6 Drift), it is an external or part of one, or it is a
  directory that only holds externals (DEC-47); `direction` is `you`, `src`,
  `both` or `run`; `default_fix` is `apply`, `re-add` or `merge`; `columns` is
  chezmoi's two status characters (`"MM"`, `" R"`); `tags` is a list from
  `tmpl`, `enc`, `exec`, `link`, `ext`, `dir`, in that order. Rows are in the
  Drift view's sort order. Exit 0 whether or not anything drifted.
- `verify --json`: `{"verified": bool, "failing": [target, …]}`, where
  `failing` is every status row whose second column is set, scripts
  included, as absolute targets in the Drift view's sort order. Exit 0 when
  verified, 1 when not.

- `files --json`: `{"files": [{"target", "source", "kind", "tags",
  "drift"}]}`, by absolute target path in code-point order. `target`,
  `source` and `tags` are as in `status`; `kind` is `file`, `dir`, `symlink`,
  `script` or `remove` (a remove rule's target); `drift` is the row's
  direction in `status`, or `null`. chezmoi's special files aren't listed.
- `unmanaged --json`: `{"unmanaged": [{"target", "kind"}]}` in the same
  order, `kind` being `file`, `dir`, `symlink` or `other`. It looks under the
  paths given, else `adopt.roots`; a given path that doesn't exist or is
  outside the destination is a usage error, a missing root is skipped. A
  wholly unmanaged directory is one entry, and nothing in it is listed again
  when paths overlap. A managed or ignored path lists nothing, and neither does
  one inside a directory a remove rule deletes (DEC-53).

Both exit 0 whatever they list, and without `--json` print one line per entry.

Without `--json`, `status` prints one line per row in the same order: the
direction as the Drift view shows it, the two status columns, the target, the
default fix and the tags. A target under `$HOME` shows as `~/…`. With no rows
it prints `✓ in sync`. `verify` prints `✓ verify`, or `✗ verify` followed by
the failing targets, one per line.

```
both  MM  ~/.claude/settings.json  merge
you→  MM  ~/.zshrc                 re-add
src→   M  ~/.gitconfig             apply   tmpl
run    R  ~/install-brew.sh        apply
```

Behaviour lives in `ops.py`; the CLI and the TUI both call it.

## 8. `cheztui edit` and the agent skill

Absorbs the `chezmoi-edit` skill and its `chezmoi-editor.py` script.

### Command

```sh
cheztui edit ~/.zshrc --ops /path/ops.json --dry-run   # print unified diff, write nothing
cheztui edit ~/.zshrc --ops /path/ops.json             # apply, commit (via chezmoi), verify
cheztui edit ~/.zshrc --ops -                          # spec on stdin
```

It takes one target per call (DEC-11): a failure affects only that file, and
each successful call produces one commit. The target has `~` expanded and is
made absolute against the working directory, without resolving symlinks. A
spec that can't be read or parsed is a refusal (exit 1), before any chezmoi
call.

It runs as one procedure, refusing at the first step that fails:

1. **Managed?** A target chezmoi doesn't manage, or one outside the
   destination, is refused (exit 1) with a message pointing at `cheztui add`;
   any other failed read exits 3 (DEC-25). An external, or a target that isn't
   a regular file, is refused: `cheztui edit` changes one file's text, and
   applying an edited script would run it (DEC-31).
2. **Template?** If chezmoi lists it as a template, say so in the output
   (and in `--json`), since the applied result differs from the edit.
3. **Drift?** If `chezmoi status <target>` is non-empty, refuse (exit 1):
   applying would clobber the target. `--allow-drift` overrides, and passes
   `--force` so the apply overwrites the target's change. Without it, the
   status is read again before the command (step 7), between the check for
   chezmoi's lock and the pre-flight (§5): a target changed by then is refused
   the same way, with nothing written. One changed later, during the pre-flight
   or while chezmoi runs the editor, isn't caught: chezmoi then fails rather
   than overwrite it, and the edit stays in the source, uncommitted (*Failures
   after the write starts* below).
4. **Pre-flight.** The write path's pre-flight (§5); a dirty tree that blocks
   is a refusal listing the stray files. A pre-flight that can't read git
   (git missing, or no repository) exits 3 like a failed chezmoi read
   (DEC-41). Also refuse if chezmoi's
   `edit.command` is set: chezmoi then runs that editor and ignores `$EDITOR`,
   so step 7 can't hand the change over (DEC-31).
5. **Apply ops** to the source text in memory; on any failure, exit 1 having
   written nothing. The text is the source's exact bytes, decoded as UTF-8
   (any other encoding is refused), line endings kept, and decrypted through
   chezmoi when the source is encrypted.
6. **`--dry-run`** (or the global `-n`) prints the unified diff and stops.
   The diff is masked for encrypted targets and `always_mask` files unless
   `--reveal` is passed (DEC-17).
7. **Write** by running `chezmoi edit --apply --hardlink=false [--force]
   <target>` with cheztui's internal `_editor` as `$EDITOR` and `$VISUAL`,
   through the write path (§5, DEC-27). `_editor` re-applies the spec to the
   file chezmoi hands it and writes, in place, only when the result's sha256
   is the one the dry run computed, so what lands is what the dry run showed.
   It runs as `python -P -m cheztui _editor`, so a module in the working
   directory can't shadow one cheztui imports. The spec reaches it in a 0600
   file named by `CHEZTUI_EDIT_SPEC`, in a temporary directory of cheztui's
   own, deleted afterwards (DEC-18).
   For an encrypted source, `_editor` first records, beside that file, which
   one chezmoi gave it, so that a stopped write's copy can be emptied (§5).
8. **Verify:** `verified` is true when the source, read again, gives the
   expected hash and `chezmoi verify <target>` exits 0.

**The diff** is a unified diff of the source text with three lines of
context, its headers naming the target relative to the destination. Lines end
at `\n` alone, so its hunks match `git diff`'s (§5 Secrets, *Diffs*), and a
line without a final newline is followed by `\ No newline at end of file`.

### Ops spec

Compatible with `chezmoi-editor.py`, so existing specs keep working:

```json
{
  "skip_if_contains": "alias buccl=",
  "ops": [
    {"op": "insert_after", "anchor": "alias ssbrew='brew list | fzf'\n",
     "text": "\n# Upgrade Claude Code cask\nalias buccl='brew upgrade claude-code@latest'\n"}
  ]
}
```

| Op | Fields | Does |
|---|---|---|
| `replace` | `old`, `new` | replaces each occurrence |
| `delete` | `old` | removes each occurrence |
| `insert_after`, `insert_before` | `anchor`, `text` | puts `text` after or before each occurrence |
| `append` | `text` | adds it at the end, after a newline if the text lacks one |
| `prepend` | `text` | adds it at the start |
| `regex_replace` | `pattern`, `repl`, `flags` (from `msix`) | Python's `re.sub` |

- The spec is an object, or a bare list of ops; `ops` must not be empty.
  Unknown keys are ignored, and every text field must be a string.
- `count` is an assertion on how many times an op matches: a positive integer
  (default 1) or `"all"` (any number ≥ 1). `append` and `prepend` don't check
  it.
- `skip_if_contains`, when the source contains it, makes the call a no-op
  (exit 0) before any op is looked at.
- Ops apply in order, each to the previous one's result. A result identical to
  the source is an error.

**Output.** Human output is the diff on stdout, then one result line; notes,
warnings and refusals go to stderr, in JSON mode too.

| Case | Result line |
|---|---|
| committed | `edited ~/.zshrc → a1b2c3d "Update .zshrc" (pushed)`, or `(not pushed)` |
| no commit | `edited ~/.zshrc (not committed)`, or `(no commit)` |
| dry run | `would edit ~/.zshrc (dry run)` |
| skipped | `skipped ~/.zshrc: already contains 'alias buccl=', leaving unchanged` |

`--json` output: `{target, source, template, encrypted, skipped, diff,
commit, pushed, verified}`. `target` and `source` are absolute; `diff` is
the unified diff (masked as above), `""` when skipped; `commit` is
`{"sha", "subject"}` (the full sha) or `null`; `pushed` is `true`, `false`
or `null` (DEC-19); `verified` is `null` on a dry run or a skip. A refusal
exits 1 with `{"error": "…", "stray": [path, …]}` on stdout, `stray` only
for a dirty tree.

**Failures after the write starts.** When the chezmoi command fails, is stopped
by a second Ctrl-C (§5), or runs but the target doesn't verify, the exit is 1:
`--json` prints the success shape plus `"error"`, and human output prints
chezmoi's masked stderr and the error. When a failed command leaves a commit, or
an uncommitted change with auto-commit on, the error says so. A read that fails
during the verification is such a failure too, not §7's exit 3: `verified` is
`false`, and the error says that the write finished but couldn't be verified,
why, and what is committed. Exit codes otherwise follow §7.

### New files

`cheztui add <path> [--template] [--encrypt] [--dry-run] [--reveal]` wraps
`chezmoi add` with the same pre-flight, write path and result report. It takes
one path, a file or a directory added recursively.

- A path chezmoi already manages is refused, pointing at `cheztui edit`
  (DEC-19), and so is a directory holding a managed entry, since `chezmoi add`
  would overwrite that entry's source (DEC-31). So is a path reached through a
  symlink below the destination (§6 Adopt, *Add*), or one that a remove rule
  deletes or that is inside a directory one deletes (DEC-53).
- The diff is the output of `chezmoi add --dry-run --verbose`. A failed dry
  run (a path that doesn't exist, or isn't under the destination) and an empty
  one (an ignored path) are refusals.
- The diff is masked whole for `--encrypt`, and when the path, or any file
  under a directory path, matches `always_mask`, unless `--reveal`.
- `verified` is true when chezmoi now manages the path and `chezmoi verify
  <path>` exits 0.

Output follows `edit`'s. `--json` output: `{target, source, template,
encrypted, diff, commit, pushed, verified}`, where `template` and `encrypted`
are the flags given and `source` is `null` on a dry run.

### Skill

`skills/cheztui/SKILL.md` teaches agents to use the CLI with `--json`, never
the TUI; the repo is also a Claude Code plugin marketplace for it
(`.claude-plugin/`). cheztui's refusals are its safety, so the skill says what
each one asks of the agent, not how to get past it (DEC-39). It names no
private paths and no other skill, and a test parses every `cheztui` command
line in it (§11).

## 9. Configuration

`~/.config/cheztui/config.toml` (`$XDG_CONFIG_HOME/cheztui/config.toml`
when `XDG_CONFIG_HOME` is set and not empty). A missing file means the
defaults below; cheztui creates the file only when the settings screen
saves. Each table arrives with the feature that reads it: v0.1 reads `[ui]`,
`[refresh]` and `[secrets]`, v0.2 `[adopt]`.

- An unknown key or table is kept and ignored.
- A file that can't be read or isn't valid TOML, or a known value of the wrong
  type or out of range, is a config error: CLI exit 2, and the TUI doesn't
  start. So is a `ui.theme` Textual doesn't know, checked when the TUI starts.
- `adopt.roots` are paths, not globs: a leading `~/` is the destination
  directory, and one that starts with neither `~/` nor `/` is relative to it,
  as for the masking globs (DEC-26). A root outside the destination is an
  error naming it: exit 2 from `cheztui unmanaged`, and shown in the Adopt
  view, which alone it affects.
- Saving keeps the file's comments and order, and writes in place, so a
  symlinked config stays a symlink.

The settings screen (`,`) edits the scalar settings; `e` there opens the file
in `$EDITOR` for the lists. A change is validated as the file would be, saved
at once, and takes effect at once (DEC-33); one that is invalid or can't be
saved leaves the previous value in the file and in effect (#32). `-n` doesn't
apply: it covers chezmoi calls, not cheztui's own config.

```toml
[ui]
theme = "textual-dark"          # any Textual theme
diff_context = 3
narrow_breakpoint = 100

[adopt]
roots = ["~/.config", "~/.local/bin", "~/.ssh"]

[secrets]
mask_patterns = ["token", "secret", "password", "passwd", "api[_-]?key"]
token_formats = true            # ghp_, sk-, AKIA, xox, PEM blocks…
never_mask = ["~/.config/karabiner/**", "~/.config/ghostty/config"]
always_mask = ["~/.netrc", "~/.ssh/id_*", "**/.env"]

[refresh]
watch = true
debounce_ms = 300

[preview]
docker_images = ["ubuntu:24.04", "debian:12"]
ssh_hosts = []

[profiles.work-linux]           # machine override profiles for Data/Preview
os = "linux"
hostname = "work-laptop"
```

## 10. Architecture

```
src/cheztui/
  cli.py          argparse entry; `cheztui` → TUI, subcommands → ops
  ops.py          all behaviour; returns dataclasses; used by CLI and TUI
  runner.py       the async subprocess runner chezmoi.py and git.py share
  chezmoi.py      async wrapper around the chezmoi binary (--no-tty,
                  --config/--source, -n); typed parsers for each JSON output
  git.py          source-repo queries (porcelain status, ahead/behind, log, HEAD)
  special.py      chezmoi's special files: finding them, ignore- and
                  remove-rule text, the rules in a file, the editor's argv
                  (pure; ops.py reads, writes and commits)
  edit.py         ops-spec engine + `_editor` entry point (in-place writes)
  secrets.py      masking
  state.py        chezmoi persistent-state reads/resets
  preview.py      temp-dir / docker / ssh back ends
  config.py       TOML load/save
  watch.py        filesystem watching (watchfiles)
  tui/
    app.py        app, header, view tabs, log line, key bar, reads
    keys.py       the key declarations: bindings, key bar, help, palette
    screens.py    help, command palette, session log
    settings.py   the settings screen
    views/        base.py (the list and detail panes, filter, selection)
                  entry.py (Drift's actions and the masked body, shared)
                  tree.py (what the tree views share)
                  drift.py files.py scripts.py data.py externals.py
                  adopt.py secrets.py health.py repo.py preview.py
    widgets/      diff.py (highlighted unified diff), confirm.py (preview
                  modal), picker.py (flags/attributes)
```

- One chezmoi call per data source per refresh; results cached and shared
  across views (DEC-6).
- `watch.py` knows nothing of Textual or chezmoi: given a source dir, the
  targets and a debounce, it calls back when a refresh is due, and can be
  paused and resumed. The TUI owns what a refresh does and when one waits (§5
  Refresh, DEC-37).
- `chezmoi.py` and `git.py` take a runner, so TUI tests swap in
  `tests/fake_chezmoi.py` and integration tests run the real binary against
  scratch dirs. A runner is an async callable `(argv, *, cwd=None, env=None,
  stdin=None)` returning the exit code, stdout and stderr as bytes; `env` is
  merged over the process environment. The default one is done once the child
  has exited, with the output written by then; it doesn't wait for a helper the
  child leaves running (#126). It kills the child when the awaiting task is
  cancelled (DEC-6); writes are protected from that (§5). Under a `runner.Guard`,
  which the CLI gives `WriteOps`, the child gets a session of its own (DEC-55).
  Front ends start their event loop with `runner.run`, which kills and waits for
  the processes still running when the command or the TUI ends (#93).
- Interactive writes can take a front-end-supplied runner for terminal I/O;
  `ops.py` still owns the command, pre-flight and result. The TUI supplies
  suspension, not a second write implementation.
- `chezmoi git` runs git for real even with `--dry-run`, so under `-n` cheztui
  never calls it.
- Every chezmoi call is `chezmoi --no-tty`, then `--config`, `--source`,
  `--destination` and `--dry-run` when set, then the command. The version
  check (DEC-21) runs once per run, called by the front end at start.
- Errors: chezmoi missing, too old, or printing output its parser can't read
  is "chezmoi missing or broken" (CLI exit 3); a chezmoi command that exits
  non-zero is a failure carrying its stderr.
- chezmoi locks its persistent state: reads share the lock, and a write holds it
  alone until it ends, its commit, push and scripts included. A read that finds it
  held, by cheztui's own write or another program's, is run again until the write
  ends, for 30 seconds at most; then chezmoi's error is the failure. What takes
  several commands (a write's preparation, the Drift, Files and Adopt reads) starts
  over from its first one instead, so nothing it checked is older than the wait. No
  dry run is run again on its own, since it can commit (§5 *Pre-flight*), and no
  write at all, since it may have got part-way.
- `git.py` runs git in chezmoi's `workingTree` (from `dump-config`), with
  `GIT_OPTIONAL_LOCKS=0` so its reads never take the index lock from a
  chezmoi write.
- Prefer machine-readable output (`--format=json`, `--path-style=all`,
  `--no-pager`); parse text only where chezmoi has no JSON (`status`,
  `doctor`), with parsers that handle paths containing spaces.

## 11. Testing

- **Never touch the real source dir or home.** Tests build a scratch HOME
  and source dir (a real git repo) per test and point chezmoi at them with
  `--source`, `--destination`, `--config`, with `HOME`, the `XDG_*` dirs and
  git's config set to scratch ones too. One shared pytest fixture builds this
  setup; the scratch config never enables `autoPush`, and the scratch repo has
  no remote (a test of push state sets a local branch as the upstream). The
  chezmoi config sits in its own scratch dir, never the scratch home or a dir
  containing it: chezmoi refuses to add anything under its config file's dir.
  The suite enforces this: an audit hook checks the environment of each chezmoi,
  git and Python (which runs cheztui) that a test starts, and refuses the start,
  failing the test, when `HOME`, an `XDG_*` dir or git's config isn't a scratch
  one. It doesn't look inside a shell command.
- **Recorded fixtures** (`tests/fixtures/chezmoi/`) come from real chezmoi
  in a scratch setup, with no machine path committed; a README there names the
  chezmoi version and the commands.
- **Unit:** parsers against the recorded fixtures; the ops engine; masking.
- **Integration:** `ops.py` against a real `chezmoi` binary in the scratch
  setup (skipped if chezmoi isn't installed).
- **Fake:** `tests/fake_chezmoi.py` gives TUI tests canned states, its drifted
  one replayed from the recorded fixtures, so it can't differ from what real
  chezmoi prints.
- **TUI:** `App.run_test()` and snapshot tests.
- **Skill:** `tests/test_skill.py` parses every `cheztui` line in the skill's
  `sh` blocks with the CLI's parser, and runs the skill's flow in the scratch
  setup, checking §7's and §8's shapes and exit codes.
- **In parallel:** `make check` and CI split the suite across processes
  (pytest-xdist), one per core and five at most. `pytest` on its own runs one
  process.
- **CI:** Linux; macOS is checked by local runs before each push (DEC-24).
  The test job installs chezmoi at the floor version
  (DEC-21), so integration tests run in CI against the oldest chezmoi cheztui
  supports, while a maintainer's machine runs them against a current one
  (DEC-24). A pull request that only touches files no check reads (the
  workflow's `SKIP` list) skips these checks, and **CI passed** still reports.

## 12. Milestones

Each milestone is releasable.

**v0.1 — Drift and edit** (released 2026-10): the app frame, the Drift view,
the write path, masking, watching, the `status`, `verify`, `edit` and `add`
commands, and the agent skill.

**v0.2 — Files and Adopt**
- Files view (tree, Drift's actions, attribute picker, destroy, ignore,
  special files group).
- Adopt view (unmanaged, ignore rules, add flags, `.chezmoiremove`).
- CLI: `files`, `unmanaged`.

**v0.3 — Scripts and Data**
- Script ledger with state reset.
- Data & Templates workbench, live render, machine override profiles.
- CLI: `scripts`, `scripts reset`, `data`, `render`.

**v0.4 — Secrets, Externals, Health**
- Secrets & Encryption view (masking itself ships in v0.1).
- Externals view with refresh.
- Health view (doctor, verify, upgrade).
- CLI: `externals`, `doctor`.

**v0.5 — Repo and Preview**
- Repo view (log, pull+apply with preview, push, restore, lazygit).
- Preview: temp dir, then Docker and SSH.
- CLI: `preview`.
