# Decisions

Settled questions, so they aren't reopened by accident. Each entry says what
was decided and why, and is cited from the docs and the code as `(DEC-n)`.

- An entry is a choice that had real alternatives and that the maintainer
  ruled on. Implementation details (wording, layout, internal structure) are
  not entries: the code and its tests record them.
- Add new entries at the end, numbered one past the greatest existing ID,
  with the month they were settled.
- To change one, discuss it first, then edit the entry in place (don't delete
  it) and add one line: "Changed YYYY-MM: … because …". Update every doc and
  code site that cites it. Never give a changed decision a new ID, and never
  append "clarified" paragraphs: if the wording was unclear, fix the wording.

Each entry has this shape:

```markdown
## DEC-1: <short title> (YYYY-MM)

What was decided and why, in a paragraph or two: the alternatives it rules
out and the reason they lost.

*Where:* the docs that carry the rule, if any.
```

## DEC-1: Drift first (2026-10)

The app opens on the Drift view. The question a user brings to cheztui is
what drifted and how to fix it, so the home view answers it. When nothing has
drifted, the Drift view shows one line: `✓ in sync`.

*Where:* `docs/spec.md` §3, §6 (Drift).

## DEC-2: One layout everywhere (2026-10)

Every view fills the same frame: header, view tabs, list on the left, detail
on the right, log line, key bar. A user learns the frame once and can move
between views without reorienting. Terminals narrower than 100 columns stack
the detail under the list.

*Where:* `docs/spec.md` §3, §4.

## DEC-3: Single-key actions, and a key bar of working keys (2026-10)

Actions are single letters on the selected row, with no nested menus. The key
bar lists only the keys that work in the current view at that moment. `:`
opens a command palette for everything else, and `?` shows full help.

*Where:* `docs/spec.md` §3, §5 (Keys).

## DEC-4: Preview, then one key (2026-10)

A write opens a compact preview modal. Enter confirms and Esc cancels. The
user sees the exact command and its dry-run result before anything changes.

Interactive writes (edit and merge, which hand off to the user's editor or
merge tool) open no modal. They still run the pre-flight and show the result
(DEC-8).

Changed 2026-10: interactive writes lost the modal, because there is no dry
run to show and the editor is where the user reviews the change.

*Where:* `docs/spec.md` §3, §5 (Write flow).

## DEC-5: Show the result (2026-10)

After a write, the log line shows the outcome, the commit chezmoi made, and
whether chezmoi pushed it. chezmoi may auto-commit and auto-push, so the user
needs to see what reached the source repo.

*Where:* `docs/spec.md` §3, §5 (Write flow).

## DEC-6: Async, cached reads (2026-10)

Reads run asynchronously and are cached. The UI never blocks on chezmoi. Each
data source gets one chezmoi call per refresh, shared across views. Long
operations show progress in the log line and can be cancelled.

*Where:* `docs/spec.md` §3, §10.

## DEC-7: Quiet (2026-10)

No emoji and no banners. Each status has a glyph as well as a colour, so the
UI still works without colour.

*Where:* `docs/spec.md` §3.

## DEC-8: One write path (2026-10)

Every write (apply, re-add, add, merge, forget, destroy, chattr, ignore, state
reset, external refresh, edit, update) goes through the same four steps:

1. **Pre-flight.** When chezmoi auto-commits (DEC-23), the source tree must
   be clean (`git status --porcelain` in the source dir). A dirty tree
   blocks the action, and the preview lists the stray files, since chezmoi's
   auto-commit would sweep them into its commit. When it doesn't, the
   preview lists the uncommitted files as a warning, and the result says the
   change is waiting uncommitted. The pre-flight runs before
   the preview's dry run too: chezmoi auto-commits a dirty tree even on a
   `--dry-run` of a command that writes the source.
2. **Preview modal.** The exact command, the targets, and a dry-run result
   (`chezmoi <cmd> --dry-run --verbose` where chezmoi supports it, else a
   computed diff). Batch actions get a per-file summary with expandable diffs.
3. **Confirm.** Enter runs; Esc cancels.
4. **Result.** The log line shows the outcome, the commit (from the source
   repo's `HEAD` before and after), and the push state. Views refresh.

A global `--dry-run` (`-n`) passes `-n` to every chezmoi call and marks the
header `DRY RUN`.

Interactive writes (edit, merge) skip steps 2 and 3 (DEC-4).

Changed 2026-10: a dirty tree blocks only when chezmoi auto-commits, because
otherwise nothing sweeps stray files into a commit, and every write to the
source would block the next one.

*Where:* `docs/spec.md` §5 (Write flow), §8.

## DEC-9: Restore from a commit stays in the Repo view (2026-10)

The Repo view restores a file to a chosen commit's version. cheztui reads the
old source with `git show <commit>:<source-path>` and writes it through
`chezmoi edit --apply`, the same entry point `cheztui edit` uses. The restore
therefore gets the usual preview, apply and commit (DEC-8).

*Where:* `docs/spec.md` §6 (Repo).

## DEC-10: Masking by name patterns and token formats (2026-10)

cheztui masks secret-looking values in decrypted contents and rendered
templates. It detects them from password-manager template functions,
encrypted file bodies, keys matching configurable name patterns, and common
token formats (GitHub, `sk-…`, AWS access keys, Slack, PEM private-key
blocks). Two config glob lists adjust detection per file: `never_mask` for
files where the name patterns misfire, and `always_mask` for files masked
whole. Nothing decrypted reaches disk, the session log, or `--json` output
unless `--reveal` is passed.

*Where:* `docs/spec.md` §5 (Secrets), §9.

## DEC-11: `cheztui edit` takes one target per call (2026-10)

A failure then affects only that file, and each successful call makes one
commit. Agents call it once per file. Its ops spec stays compatible with the
`chezmoi-editor.py` script it replaces, so existing specs keep working.

*Where:* `docs/spec.md` §8.

## DEC-12: The Homebrew formula depends on chezmoi (2026-10)

`johnfoland/tap/cheztui` declares `depends_on "chezmoi"`. cheztui does nothing
without the chezmoi binary.

It also declares `depends_on "rust" => :build`. Homebrew builds every
resource from its sdist, and watchfiles is a Rust extension (maturin), so
without a Rust toolchain the install fails; the homebrew-core formulas that
vendor watchfiles do the same.

*Where:* `docs/spec.md` §2; `scripts/formula.py`; CONTRIBUTING.md (Homebrew).

## DEC-13: Every read and write goes through the chezmoi binary (2026-10)

cheztui shells out to `chezmoi` and never parses or writes the source state
format itself. The exceptions read `.chezmoiignore` and `.chezmoiexternal.*`
for display. It prefers chezmoi's machine-readable output (`--format=json`,
`--path-style=all`) and parses text only where chezmoi has no JSON (`status`,
`doctor`).

Changed 2026-12: cheztui also lists, reads and writes chezmoi's special files
(`.chezmoiignore`, `.chezmoiremove` and the rest) itself, because chezmoi has
no command that edits them (DEC-43).

*Where:* `docs/spec.md` §1 (Non-goals), §5 (Special files), §10.

## DEC-14: Drift direction from status plus the last-written hash (2026-10)

`chezmoi status` prints `MM` both when only the target changed and when both
sides did, so its columns alone can't tell `you→` from `both`. cheztui
classifies each status row like this:

- second column `R`: `run`;
- first column blank, second set: `src→`;
- first column set: `you→` when the target state's contents hash equals the
  `contentsSHA256` chezmoi recorded when it last wrote the entry (its
  `entryState`, from `chezmoi state dump --format=json`), else `both`.

The target-state contents come from `chezmoi dump --format=json` over the rows
whose first column is set; cheztui hashes them in memory and keeps nothing.
Rows whose second column is blank are not drift (chezmoi doesn't list them).

"Contents hash" depends on the entry's type. A file hashes its contents (from
`chezmoi cat <target>` when `dump` couldn't carry the bytes as UTF-8), a
symlink hashes its link target, and a directory compares its permission bits
with the recorded mode's. A target with no recorded state, a recorded type
that differs from the target state's, or no target-state entry is `both`:
there is nothing recorded for it to agree with.

Each row has one default fix, run by `enter`: the first line of this table
that matches.

| Row | Default fix |
|---|---|
| `run` | apply (runs the script) |
| `src→` | apply |
| the target was deleted (first column `D`) | apply (restores it) |
| `you→` or `both`, a directory, a symlink, or no target-state entry | apply, with a warning that it overwrites your change (`chezmoi merge` refuses anything but a regular file) |
| `you→`, a template | merge (`chezmoi re-add` skips templates without a word) |
| `you→` | re-add |
| `both` | merge |

Comparing status with a re-render of the template each time was the
alternative; the recorded hash is what chezmoi itself uses to say "has changed
since chezmoi last wrote it", so cheztui agrees with chezmoi's own prompt.

Changed 2026-10: a deleted target's default fix went from forget to apply,
because forget is committed and pushed at once under auto-push, and a file
deleted by accident should come back on `enter`. Forget stays on `x`.

Changed 2026-12: the directory and symlink line comes before the template one,
because template symlinks now have the `tmpl` tag (DEC-15) and `chezmoi merge`
refuses them.

*Where:* `docs/spec.md` §6 (Drift).

## DEC-15: Row tags come from chezmoi, not from source filenames (2026-10)

`chezmoi managed --format=json` gives paths only. cheztui gets `enc` and `ext`
from `chezmoi managed --include=encrypted|externals`, `tmpl` from what
`--exclude=templates` leaves out, and `dir`, `link` and `exec` from the `type`
and `perm` fields of `chezmoi dump --format=json`. Decoding prefixes such as
`encrypted_` or `executable_` would parse the source state format, which DEC-13
rules out. `cheztui edit` asks chezmoi the same way.

Changed 2026-12: `tmpl` came from `--include=templates`, which misses template
scripts, symlinks and `modify_` files, because a secret they render was then
not masked whole (#98).

*Where:* `docs/spec.md` §6 (Drift), §10.

## DEC-16: Apply and forget after a preview pass `--force`; apply-all ticks only safe rows (2026-10)

`chezmoi apply` on a target the user changed stops to ask "has changed since
chezmoi last wrote it", `chezmoi forget` asks before every removal, and with
`--no-tty` those prompts fail. The preview modal is cheztui's confirmation, so
apply and forget run with `--force`, for the dry run and for the real run. Because of that, `A` (apply all) lists every drift row
but ticks only `src→` and `run` rows; `you→` and `both` rows start unticked,
marked as overwriting the user's change, and the user ticks them on purpose.

Changed 2026-12: rows whose apply deletes the target (status's second column
is `D`) start unticked too, marked as deleting it, because a remove rule or an
exact directory deletes files the repo has no copy of.

*Where:* `docs/spec.md` §5 (Write flow), §6 (Drift).

## DEC-17: Masking ships with v0.1 (2026-10)

The first draft placed masking in v0.4 with the Secrets view. v0.1's diff pane
and template toggle would then show rendered secrets and decrypted files in
the clear, so masking (DEC-10) ships with v0.1 and the Secrets view stays in
v0.4. The rules that the first draft left open:

- The TUI masks every diff and rendered body it displays, whatever the file.
- A template whose source calls a password-manager function is masked whole:
  cheztui can't map a rendered line back to the call that produced it.
- `cheztui edit` and `cheztui add` mask their diff only for encrypted targets
  and `always_mask` files. Other sources are plain text the agent already
  read, and a masked diff would hide the change it is checking. `--reveal`
  shows the diff in the clear.
- A masked value prints as `********`, whatever its length.

*Where:* `docs/spec.md` §5 (Secrets), §8, §12.

## DEC-18: How `cheztui edit` hands the change to chezmoi (2026-10)

cheztui computes the new text in memory first: for an encrypted source it
reads the plaintext with `chezmoi decrypt`. It then runs
`chezmoi edit --apply --hardlink=false` with `cheztui _editor` as the editor.
The ops spec and the hash of the expected result reach `_editor` through a
temporary file (mode 0600, deleted afterwards) named by the
`CHEZTUI_EDIT_SPEC` environment variable. `_editor` re-applies the spec to the
file chezmoi hands it (plaintext, for an encrypted source) and refuses, writing
nothing, unless the result matches the expected hash, so what lands is what
the dry run showed. It writes in place, never by rename. `--allow-drift`
passes `--force`, since applying then overwrites the target's change.

`_editor` runs as the running interpreter's `python -P -m cheztui _editor`.
Plain `-m` puts the working directory first on `sys.path`, and chezmoi runs
the editor in the caller's working directory, so a `difflib.py` or `json.py`
there would run in place of the standard library's. `-I` would also drop user
site-packages and `PYTHONPATH`, which an install may rely on.

*Where:* `docs/spec.md` §8.

## DEC-19: CLI contracts for v0.1 (2026-10)

- A global `--destination PATH` joins `--source` and `--chezmoi-config`, so
  tests and unusual setups can point every chezmoi call at one place.
- `cheztui add` takes one path per call, like `edit` (DEC-11), and refuses a
  path chezmoi already manages, pointing at `cheztui edit`.
- `pushed` is `true` when the upstream branch (`@{u}`) contains the new
  commit after the write, `false` when there is a commit that the upstream
  doesn't contain (or no upstream), and `null` when no commit was made.
  cheztui doesn't fetch to decide.
- `verified` comes from `chezmoi verify <target>`; the `verify` command's
  failing list comes from `chezmoi status` (rows whose second column is set,
  scripts included, as `chezmoi verify` counts them).
- The JSON shapes in `docs/spec.md` §7 and §8 are the contract; fields are
  only added, never renamed, before 1.0.

*Where:* `docs/spec.md` §7, §8.

## DEC-20: The TUI shows only views that exist (2026-10)

Until a view lands, its tab is absent and its number key does nothing. The
numbers stay as `docs/spec.md` §4 assigns them, so they don't move as views
arrive. Placeholder tabs would be keys that don't work, against DEC-3.

*Where:* `docs/spec.md` §4.

## DEC-21: chezmoi 2.60 is the floor (2026-10)

cheztui needs `managed --format=json --path-style=all`, `dump --format=json`,
`state dump --format=json`, `dump-config --format=json` and `edit
--hardlink`. It requires chezmoi 2.60 or later, checks `chezmoi --version`
once per run, and exits 3 (CLI) or shows the error (TUI) below it. Raise the
floor here when a feature needs a newer chezmoi, and raise CI's pinned
version with it (DEC-24).

A version string that isn't `vX.Y.Z` passes the check. A
chezmoi built from source prints `dev`, and refusing it would lock out the
people most likely to run a new chezmoi; anything released prints a number.

*Where:* `docs/spec.md` §2.

## DEC-22: Adopt's `.chezmoiremove` key is `X` (2026-10)

`R` is the global reveal key (§5), and the Adopt detail pane shows a masked
preview, so Adopt can't also use `R` for "add a `.chezmoiremove` entry". The
action takes `X`: like destroy in the Files view, it makes chezmoi delete the
target, and the capital marks it as destructive. `R` reveals in every view.

*Where:* `docs/spec.md` §6 (Adopt).

## DEC-23: `git.autoPush` counts as autoCommit (2026-10)

chezmoi commits a write when `git.autoPush` is set even with
`git.autoCommit` off (observed with chezmoi 2.60 and 2.71: a `re-add` under
`autoPush = true` alone made a commit, then failed to push). Every rule that
asks whether chezmoi auto-commits (the clean-tree block of DEC-8, `cheztui
edit`'s step 4) therefore reads it as `git.autoCommit or git.autoPush`.
Reading `autoCommit` alone would let a dirty tree through to a commit that
sweeps the stray files in and pushes them. `dump-config --format=json` spells
the keys `git.autocommit` and `git.autopush`.

*Where:* `docs/spec.md` §5 (Write flow), §8.

## DEC-24: CI runs the integration tests against the floor chezmoi (2026-10)

The integration tests skip when `chezmoi` isn't installed, and CI's runners
don't have it, so they would never run there. The test job installs chezmoi
at the floor version from DEC-21 (2.60.0), on Linux. CI then proves
the floor is real, and a maintainer's machine, which runs a current chezmoi,
covers the newest release. Installing the latest in CI instead would leave
the floor untested; the parsers' recorded fixtures cover one fixed version
either way.

Changed 2026-12: CI no longer runs the tests on macOS, because its runners
are slow to get and the maintainer runs `make check` on a Mac before every
push. The floor is therefore proven on Linux only.

*Where:* `docs/spec.md` §11; `.github/workflows/ci.yml`.

## DEC-25: A failed chezmoi read exits 3 (2026-10)

When chezmoi itself fails a read cheztui needs (a template error makes
`chezmoi status` exit non-zero, say), the CLI exits 3, the code for chezmoi
missing or broken, and prints chezmoi's last error line on stderr. Exit 1
means a target failed or was refused, and for `verify` that the targets
differ; folding a failed read into it would let an agent take "couldn't
look" for "drifted". The read produced no result, so nothing goes on stdout,
with or without `--json`.

*Where:* `docs/spec.md` §7.

## DEC-26: What `never_mask` turns off, and where `~` points (2026-10)

`never_mask` exists for files where the line-level detection misfires: a
keybindings file full of `key = …` lines. So it turns off only that
detection, name patterns and token formats. A file that is encrypted, or a
template that calls a password-manager function, is still masked whole,
since those reasons are facts about the file, not guesses about a line; a
glob written for a noisy config shouldn't reveal a secret store. A file in
both lists is masked whole: `always_mask` is the explicit request to hide.

A leading `~/` in either list means chezmoi's destination directory, which is
`$HOME` unless `--destination` says otherwise. Every masked body belongs to a
managed target, and targets live under the destination, so the globs mean the
same files whichever directory chezmoi is pointed at, scratch dirs in tests
included.

*Where:* `docs/spec.md` §5 (Secrets).

## DEC-27: Recheck pre-flight at execution and retain partial results (2026-10)

A preview can stay open while the source tree changes. Read effective
chezmoi config and source-repo cleanliness again before executing each
command group, so confirmation cannot bypass DEC-8. A changed source,
destination or working tree requires a new plan. Preparation failures never
count as a clean tree. These checks serialize cheztui's own writes, but do
not promise a lock against another process.

Collect HEAD before and after each attempted command, including failures:
chezmoi can commit before a later step fails. Keep ordered per-command
results, stop on the first failure, and name the groups left unrun. There is
no rollback; refusing to report an earlier commit would hide a real change.
No changed HEAD means no reported commit; source changes waiting in the tree
are distinguished from a clean no-op and a dry run. Front ends refresh after
execution attempts and cannot cancel a started write or its result collection.

*Where:* `docs/spec.md` §5 (Write flow, Preparation and execution).

## DEC-28: Explicit targets, per-target previews and ordered action groups (2026-10)

Drift actions name their targets and never run on an empty selection. Apply
and re-add use `--recursive=false` so selecting a directory doesn't apply
unticked descendants. Forgetting a directory includes all its managed
descendants in the preview and omits redundant descendant command arguments.
Eligibility comes from chezmoi metadata and destination file type, not source
filename prefixes. Excluded rows remain visible with a reason.

Preview each affected target separately, with dry-run verbose output and no
pager or colour, then execute once per action group. This lets masking use
the right target without parsing multi-file diff headers. Selected default
fixes run apply, re-add, then merge, preserving Drift order within each group;
one modal previews the non-interactive groups and names the later suspended
merges. Interactive-only actions keep DEC-4's modal-free handoff. Explicit
selection actions are `a`, `r`, `x`, `M`; `e` and `m` use the current row.
Apply-all keeps DEC-16's initial ticks; #15's proposed change is not adopted.

*Where:* `docs/spec.md` §5 (Write flow, Drift command plans), §6 (Drift).

## DEC-29: Dry-run mode never launches interactive writes (2026-10)

Global `-n` returns the interactive command and a dry-run result after
pre-flight, without starting the editor or merge tool. In a scratch setup
with chezmoi 2.71, `edit --apply --dry-run` invoked the editor and changed the
source while leaving the destination unchanged. Passing the flag alone would
therefore violate cheztui's dry-run contract. No predicted diff exists for a
user edit that hasn't happened; report that the command would run rather than
inventing one. Normal interactive execution shares pre-flight and result
collection with the rest of the write path.

*Where:* `docs/spec.md` §5 (Write flow, Interactive dry runs).

## DEC-30: Write diagnostics are masked before front-end storage (2026-10)

Mask stdout and stderr before a write plan, result, front-end error or session
log stores them. A grouped command's diagnostics cannot reliably be mapped
back to one target, so mask the output whole if any affected target requires
whole masking; otherwise use line-level detection without a file-specific
`never_mask` exemption. Per-target diffs retain their usual masking rules.
The short error comes from the last original stderr line, masked by the same
rule, with an action/exit-code fallback for empty stderr. The return code and
commit result remain visible even when all diagnostic text is masked.

This gives up some diagnostic detail to keep an encrypted or rendered secret
out of the session log. TUI reveal affects the detail pane only, never stored
diagnostics. Raw bytes remain transient inside the subprocess/write path.
If preparation fails before target masking metadata is available, mask the
diagnostic whole until it can be classified.

*Where:* `docs/spec.md` §5 (Write flow, Diagnostics; Secrets).

## DEC-31: What `cheztui edit` and `cheztui add` refuse, and how the engine reads text (2026-10)

- **Edit takes regular files only.** An external has no source file to edit,
  a symlink's source is its link target rather than text, a directory has no
  text, and `chezmoi edit --apply` on a script would run it as a side effect
  of an agent's text change. Each is refused.
- **A set `edit.command` refuses the edit.** chezmoi prefers its
  `edit.command` setting to `$VISUAL` and `$EDITOR`, and has no flag to
  override it, so the user's editor would open instead of `_editor`.
  Refusing, dry runs included, is the safe answer; rewriting the user's
  chezmoi config for the call is not.
- **Text is exact UTF-8.** The engine keeps CRLF line endings, where the
  script it replaces translated them, and refuses a source that isn't UTF-8.
- **Add refuses a directory that holds a managed entry**, since `chezmoi add`
  would overwrite that entry's source, a template's included.

*Where:* `docs/spec.md` §8 (Command, Ops spec, New files).

## DEC-32: Add reports an outside-destination path as a refusal (2026-10)

Retired 2026-12: an implementation detail; the code and its tests record it.

## DEC-33: How the app frame reads, fails, filters and saves (2026-10)

- A failed read clears the data it feeds rather than leaving the last good
  data on screen: drift that looks current but isn't is worse than an
  error in its place. A cancelled read keeps the earlier data, since the
  user chose to stop and nothing failed.
- Read diagnostics in the TUI get line-level masking with no `never_mask`
  exemption, DEC-30's rule for output that can't be assigned to a target.
  Whole masking would hide every read error behind `********`.
- Actions take only the selected rows the filter shows, so nothing hidden is
  acted on.
- The settings screen saves each change at once: no unsaved state, and no
  save key to learn.

*Where:* `docs/spec.md` §4, §5, §9.

## DEC-34: How the Drift view shows a row (2026-10)

- The diff is chezmoi's built-in diff (`--use-builtin-diff`), so a
  configured `diff.command` such as a pager-styled tool can't change what
  cheztui parses and masks; `d` is where the user's own diff tool runs.
- The detail is masked with the same classification as a write preview, so
  a file never shows more in the detail than in the preview.
- `ui.diff_context` cuts chezmoi's three lines of context rather than
  asking for more: chezmoi has no context flag, and computing diffs from
  the target files would read the destination behind chezmoi's back
  (DEC-13). Dropping the setting until a view computes its own diffs, or
  keeping it with no effect, were the alternatives.
- `R` re-reads the body unmasked instead of keeping the clear text beside
  the masked one, so nothing unmasked outlives the pane (DEC-17, DEC-30).

*Where:* `docs/spec.md` §6 (Drift), §9.

## DEC-35: How Drift actions run in the TUI (2026-10)

Retired 2026-12: an implementation detail; the code and its tests record it.

## DEC-36: The preview's and the result's small edges (2026-10)

Retired 2026-12: an implementation detail; the code and its tests record it.

## DEC-37: How watching refreshes the TUI (2026-10)

- A watch refresh is quiet: a success leaves the log line as it was. The
  user didn't ask for it, and saving a file elsewhere shouldn't wipe a
  result or an error still worth reading. A failure still replaces the line,
  so a broken read is never hidden.
- A watch refresh never cancels a read: one that falls due mid-read waits
  and runs once after it, since the running read may have read the file
  before it changed.
- A write pauses watching from execution until its refresh ends, rather
  than filtering the write's events out after the debounce: the debounce
  would deliver them after the refresh, as a second one.

*Where:* `docs/spec.md` §5 (Refresh), §9, §10.

## DEC-38: Edges of watching found while building it (2026-10)

Retired 2026-12: an implementation detail; the code and its tests record it.

## DEC-39: What the agent skill tells agents to do (2026-10)

`skills/cheztui/SKILL.md` runs unattended, in an agent
that will reach for any flag that makes a refusal go away. cheztui's
refusals are its safety, so the skill says what each one asks of the agent
rather than how to get past it:

- Agents use the `--json` CLI, never the TUI, which needs a person at the
  keys.
- `--allow-drift` overwrites the target's own change, so it is passed only
  when the user says to. A drift refusal goes to the user with the
  `cheztui status` row.
- A dirty source tree is the user's work in progress. The agent names the
  stray files and stops; it never commits, stashes or deletes them to get
  a clean tree.
- `--reveal`, and reading an encrypted file's plaintext with
  `chezmoi decrypt`, put secrets into the agent's transcript, so both wait
  for the user's go-ahead.
- What cheztui's CLI doesn't do yet (forget, rename, remove, attributes)
  goes through chezmoi's own commands after the same clean-tree check
  `cheztui edit` makes, as the skill cheztui replaces did.

The skill doesn't check or work around chezmoi's autoCommit or autoPush: a
user who turned them on wants them, and cheztui already blocks a dirty
tree when they're on (DEC-8). A test parses every `cheztui` command line in
the skill with the CLI's own parser, so a renamed flag fails the build
instead of misleading an agent.

*Where:* `docs/spec.md` §8 (Skill), §11; `skills/cheztui/SKILL.md`.

## DEC-40: Diff lines end at `\n` alone (2026-10)

Retired 2026-12: an implementation detail; the code and its tests record it.

## DEC-41: A failed git read in a scripted write's pre-flight exits 3 (2026-12)

When `cheztui edit` or `cheztui add` can't read git in chezmoi's working tree
(git isn't installed, or the working tree isn't a repository), the CLI exits 3
and prints `cheztui: <message>` on stderr, nothing on stdout, with or without
`--json`. This extends DEC-25 from chezmoi to git: the same pre-flight already
exits 3 when its chezmoi read fails, and exit 1 tells an agent to change its
request, which can't help here. The alternative was keeping the exit-1
refusal (`pre-flight failed: …`) the commands shipped with; it was a working
contract, but it read "couldn't look" as "refused". The message is git's exit
code and last stderr line, masked whole (DEC-30), or `git not found`.

*Where:* `docs/spec.md` §7, §8 (Command); `skills/cheztui/SKILL.md`.

## DEC-42: Files is the hub for every managed file; Drift stays home (2026-12)

The Files view takes every action on a managed entry, Drift's included
(apply, re-add, merge, edit, forget), as well as its own (attributes, destroy,
ignore). Before, a drifted file was only marked there and fixed in Drift. The
app still opens on Drift (DEC-1): opening on Files was the alternative, and
what drifted is still the first question. Both views share one set of
eligibility rules and one write path, so the same key does the same thing.

*Where:* `docs/spec.md` §6 (Files).

## DEC-43: cheztui edits chezmoi's special files itself, and commits them (2026-12)

`chezmoi edit` refuses `.chezmoiignore` ("not in destination directory"), so
nothing in chezmoi edits it and the other special files, or commits the
change. cheztui writes them and, when chezmoi auto-commits, commits that one
file and pushes it under auto-push, as chezmoi does for any other edit.
Leaving the commit to the user would block every later write on a dirty tree
(DEC-8); showing the files without editing them would leave out ignoring a
file.

A bad pattern in one of them makes every chezmoi command fail, so chezmoi must
read its source again before the commit. A rule cheztui wrote is taken back
out if it can't; the user's own edit is kept, uncommitted.

*Where:* `docs/spec.md` §5 (Special files).

## DEC-44: Destroy refuses a directory holding unmanaged files (2026-12)

`chezmoi destroy` on a directory deletes everything in it, and neither its dry
run nor its output mentions the files chezmoi doesn't manage (observed with
chezmoi 2.71). The repo has no copy of those, so cheztui refuses and names
them. Listing them and asking for the directory's name, and never destroying
directories, were the alternatives.

*Where:* `docs/spec.md` §5 (Destroy).

## DEC-45: Adopt lists ignore rules, not ignored files (2026-12)

The first draft listed `chezmoi ignored` entries with the rule that matched.
`chezmoi ignored` leaves out most ignored files in the home directory: in a
scratch setup it listed the source's `README.md` but not a home file the same
rules ignored. Finding them would mean matching the patterns in cheztui, which
could disagree with chezmoi. The rules, as rendered on this machine, are exact
and are what un-ignoring removes.

*Where:* `docs/spec.md` §6 (Adopt).

## DEC-46: A remove rule deletes nothing until it is applied (2026-12)

Adopt's `X` (DEC-22) only writes the `.chezmoiremove` rule. The target then
shows as drift that apply deletes, which gives a second look at a file the
repo has no copy of. Writing the rule and deleting the local copy under one
confirmation was the alternative.

*Where:* `docs/spec.md` §6 (Adopt, Drift).

## DEC-47: `source` is null for an entry with no source of its own (2026-12)

For an external, what it unpacks, and a directory that exists only to hold
one, chezmoi's metadata gives a source path that doesn't exist (observed
with chezmoi 2.60 and 2.71). `status --json` and `files --json` print `null`
instead, and the views show no source. Passing chezmoi's path through would
send an agent to a missing file; making only `files` print `null` would have
the two commands disagree about one entry. What has a source comes from
`chezmoi managed --exclude=externals`, never from looking for the file; the
user's own file inside an archive's directory is listed there and keeps its
path.

*Where:* `docs/spec.md` §7.

## DEC-48: Files actions skip rows that are hidden or in sync (2026-12)

A selected row inside a collapsed directory keeps its selection, but no action
takes it, the same rule as for a row the filter hides. Acting on it was the
alternative, and could forget or destroy something not on screen.

Drift only ever lists drifted rows; Files also lists the rest. Fixing,
applying, re-adding or merging an entry that is in sync changes nothing, so
those leave it out with that reason instead of running chezmoi for no result.
Applying a directory still doesn't apply what is in it (DEC-28).

*Where:* `docs/spec.md` §4 (List), §6 (Files).

## DEC-49: The attribute picker never changes what an entry is (2026-12)

`chezmoi chattr` also turns an entry into another type: `modify`, `script`,
`symlink`, `remove` and `external` make chezmoi read the same source as a
program to run, a link's path or a rule that deletes the target. The picker
leaves those out, because one wrong key would run or delete something on the
next apply; `chezmoi chattr` still does it by hand. `create` stays, for regular
files only, because the contents keep their meaning. Offering everything
`chattr` takes was the alternative.

Removing `encrypted` is offered, though it commits the contents in clear text,
and chezmoi may push them at once: the preview says so. Leaving it out was the
alternative, but then an entry encrypted by mistake couldn't be put right.

*Where:* `docs/spec.md` §6 (Files, Attributes).

## DEC-50: The attribute picker leaves template scripts out (2026-12)

Whatever `chezmoi chattr` changes on a template script, it also drops the
`.tmpl` from the source name, and `+template` doesn't put it back (observed
with chezmoi 2.60 and 2.71). The next apply would then run the template's text
unrendered. So the picker leaves a template script out, with the reason, and
finds one by that behaviour. Offering the change with a warning, and renaming
the source file ourselves (which DEC-13 rules out), were the alternatives.

*Where:* `docs/spec.md` §6 (Files, Attributes). Added 2026-12-24 in #96.

## DEC-51: A special file's own uncommitted change doesn't block editing it (2026-12)

An edit that leaves chezmoi unable to read its source is kept, uncommitted
(DEC-43). When chezmoi auto-commits, that leaves a dirty tree, which blocks
every write (DEC-8), the edit that would put it right included. So editing a
special file goes ahead when that file is the only uncommitted change. DEC-8's
reason doesn't apply here: cheztui commits that one file, so nothing stray is
swept in. Adding or removing a rule stays blocked, since its preview would show
the rule and commit the earlier change with it.

Sending the user to fix the file outside cheztui, and undoing their edit, were
the alternatives.

*Where:* `docs/spec.md` §5 (Special files).

## DEC-52: Adopt offers `exact` only under a managed parent (2026-12)

`chezmoi add` also adds the parent directories chezmoi doesn't manage yet. On
chezmoi 2.60, `--exact` marks those exact too: `add --exact ~/.config/app` with
`~/.config` unmanaged makes `~/.config` exact, and the next apply deletes
everything in it that chezmoi doesn't manage (chezmoi 2.71 marks only the
directory named). So Adopt offers `exact` only when the directory's parent is
already managed or is the destination, where both versions do the same.
Otherwise the directory is added without it, and `exact` can be set in Files
afterwards.

Raising the floor (DEC-21), allowing it by chezmoi's version, and setting it
with `chattr` after the add, in a second commit, were the alternatives.

*Where:* `docs/spec.md` §6 (Adopt).

## DEC-53: A remove rule for a directory names the directory alone (2026-12)

Adopt's `X` on a directory writes `dir`, not the `dir/**` an ignore rule uses.
Both delete the whole directory on apply. But `dir/**` also gives each thing in
it a drift row of its own, makes `chezmoi status` fail when one is a pipe or a
socket, and, on a machine where `dir` is a symlink, marks the files behind the
link for deletion (observed with chezmoi 2.60 and 2.71).

With `dir`, chezmoi still lists what is inside as unmanaged, and adding any of
it makes every chezmoi command fail with "inconsistent state". So Adopt and
`cheztui unmanaged` leave it out, and `cheztui add` refuses it. Writing `dir/**`,
and listing the contents as chezmoi does, were the alternatives.

*Where:* `docs/spec.md` §5 (Rules), §6 (Adopt), §7, §8 (New files).

## DEC-54: No remove rule for chezmoi's own source (2026-12)

chezmoi obeys a remove rule that matches its own source directory, a directory
above it, or the whole destination: the next apply deletes it, on every machine
(observed with chezmoi 2.60 and 2.71). Adopt's `X` leaves those out. Warning in
the preview, or leaving it to the user as chezmoi does, were the alternatives;
nobody presses `X` on `~/.local` to lose the repo that holds their dotfiles.

*Where:* `docs/spec.md` §6 (Adopt).

## DEC-55: The CLI's writes run without the terminal; a second Ctrl-C stops them (2026-12)

A terminal sends Ctrl-C to every process of a command. So one Ctrl-C in
`cheztui edit` or `add` also stopped chezmoi or its git, and left an edit
applied but uncommitted; a second one killed chezmoi part-way without a word.
Now the first only says that cheztui is waiting for the write, and that a second
one stops it. The second stays as a deliberate way out of a stuck chezmoi, and
cheztui then says what may be half done. Making the second wait too would leave
no way out short of killing cheztui.

For the first to be safe, the write must not get Ctrl-C at all. The choice (A)
is to cut it off from the terminal. The cost: nothing in the write can ask for a
passphrase or a password there, so signing or pushing with a locked key fails
at once, with an error that says so. Agents, which use these commands most, have
no terminal to type in anyway. The alternatives:

- (B) Keep the terminal, and have chezmoi ignore Ctrl-C. Passphrases can still
  be typed, but git's hooks get the Ctrl-C all the same, so the first one can
  still make a commit fail (observed with chezmoi 2.71 and git 2.54), and
  probably a push over ssh.
- (C) Hand the terminal to the write only when something in it asks for input.
  It keeps both, except that Ctrl-C at a prompt reaches the write, but takes job
  control in the write path.

This is about the command line only. In the TUI a started write still can't be
stopped (DEC-27).

*Where:* `docs/spec.md` §5 (Ctrl-C and the terminal), §7, §8.
