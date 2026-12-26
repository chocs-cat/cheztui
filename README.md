<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/johnfoland/cheztui/master/docs/logo-dark.svg">
  <img alt="cheztui" src="https://raw.githubusercontent.com/johnfoland/cheztui/master/docs/logo-light.svg" height="64">
</picture>

A clean, fast TUI for [chezmoi](https://www.chezmoi.io/): see what drifted,
which side changed, and fix it with one key.

cheztui opens on the files where your home directory and your chezmoi source
disagree, says which side changed, and offers the right fix: re-add, apply or
merge. Every write shows a preview first, and the result names the commit
chezmoi made. A `--json` CLI covers the same ground for scripts and coding
agents, including `cheztui edit` for safe scripted edits to managed files.

**Status:** v0.1 brought the Drift view and the agent CLI (`status`, `verify`,
`edit`, `add`); v0.2 adds the Files view (and `cheztui files`) and Adopt (and
`cheztui unmanaged`). The other views in [docs/spec.md](docs/spec.md) arrive
with the later [milestones](https://github.com/johnfoland/cheztui/milestones).

## Install

cheztui needs [chezmoi](https://www.chezmoi.io/) 2.60 or later. Install it one
of two ways; either gives you the `cheztui` command.

### Homebrew

```sh
brew tap johnfoland/tap
brew trust --tap johnfoland/tap
brew install johnfoland/tap/cheztui
```

The formula lives in the `johnfoland/tap` tap and brings its own Python and
chezmoi. Recent Homebrew refuses formulae from a tap you haven't trusted,
hence `brew trust`.

### PyPI

```sh
uv tool install cheztui
```

This installs cheztui from PyPI into its own environment. It needs Python
3.11 or later and chezmoi 2.60 or later on your `PATH`; `pipx install cheztui`
works the same way.

## Usage

```sh
cheztui                   # the TUI, on the Drift view (? for the keys)
cheztui status            # what drifted, which side changed, and the fix
cheztui status --json     # the same rows as JSON, for scripts and agents
cheztui files             # everything chezmoi manages, with kind, tags and drift
cheztui files --json
cheztui unmanaged         # what chezmoi doesn't manage yet, under adopt.roots
cheztui unmanaged ~/.config/nvim --json         # or under the paths given
cheztui verify            # ✓ verify, or ✗ verify and the failing targets (exit 1)
cheztui verify --json
cheztui edit ~/.zshrc --ops ops.json --dry-run  # preview source-text changes
cheztui edit ~/.zshrc --ops ops.json --json     # apply, report the commit, verify
cheztui add ~/.new-config --dry-run            # preview a new file or directory
cheztui add ~/.new-config --json               # add, report the commit, verify
```

```
both  MM  ~/.claude/settings.json  merge
you→  MM  ~/.zshrc                 re-add
src→   M  ~/.gitconfig             apply   tmpl
run    R  ~/install-brew.sh        apply
```

`you→` means you edited the target, `src→` that the source changed, `both`
that both did, and `run` that a script will run on the next apply. Global
flags go before the command and are passed to every chezmoi call:
`-n/--dry-run`, `--chezmoi-config PATH`, `--source PATH`,
`--destination PATH`. Exit codes: `0` ok, `1` refused, failed or not verified, `2` usage or
config error, `3` chezmoi missing, too old (cheztui needs 2.60 or later) or
failing, or, for `edit` and `add`, git failing in chezmoi's source repo.

Ctrl-C while `edit` or `add` writes doesn't stop the write: cheztui says it is
waiting, and prints the result. A second Ctrl-C stops it, for a chezmoi that is
stuck, and cheztui says what may be half done. It also empties the decrypted copy
that a stopped edit of an encrypted file leaves, or says where one may be left.
Ctrl-C before the write ends the command with nothing written (exit `130`).
Killing cheztui, or closing its terminal, doesn't stop a write that has started:
chezmoi goes on alone. Check `chezmoi git status` afterwards, since the commit
can fail with nobody to say so, for example when a git hook prints something.

The write can't ask you for a passphrase or a password in the terminal. If
chezmoi's commits are signed, or its pushes need a login, unlock the key in its
agent (`gpg-agent`, `ssh-agent`) or use a credential helper first. Otherwise the
commit or the push fails at once, and the error says what was left uncommitted
or not pushed.

`unmanaged` looks under `adopt.roots` in `~/.config/cheztui/config.toml`
(`~/.config`, `~/.local/bin` and `~/.ssh` by default; one that doesn't exist is
skipped). A directory with nothing managed in it is one line, and ignored files
aren't listed, nor is what is inside a directory a `.chezmoiremove` rule deletes.

### The TUI

`cheztui` opens on the Drift view: each drifted row's direction, status and
tags, and a detail pane with the default fix and chezmoi's diff, masked (`t`
shows a template's rendered output, `R` reveals). Its keys run the fixes:
`enter` the row's default fix, `a` apply, `r` re-add, `m` merge, `e` edit the
source, `d` chezmoi's own diff, and, in help (`?`) and the command palette,
`M` merge the selection, `x` forget and `A` apply all. A fix shows a preview
(the exact command and each target's dry run) and runs on `enter`; apply all
starts with only `src→` and `run` rows ticked, and leaves a row that would
delete a file unticked and marked. Edit and
merge go straight to your editor or merge tool. The log line then names the
commit chezmoi made and whether it pushed. Pressing `q` while a fix runs lets it
finish, then quits and prints that result in the terminal.

The view refreshes on its own when the source dir or a managed file changes,
`refresh.debounce_ms` (300 by default) after the last change; cheztui's own
writes refresh once. `g` refreshes by hand, and `refresh.watch = false` in
`~/.config/cheztui/config.toml`, or on the settings screen (`,`), turns
watching off. Filter, selection, the session log and settings are in help.

`2` switches to the Files view and `1` back. It lists everything chezmoi
manages as a tree: `→` and `←` open and close a directory, drifted files carry
their direction and tags, a closed directory says when something inside has
drifted, and `/` finds a file even in a closed directory. The detail shows the
source file, attributes, size and last commit, then the diff for a drifted entry
(`v` for its contents) or the contents, masked as in Drift. Drift's keys work
here on any entry, with the same previews: an entry in sync has nothing to fix,
apply, re-add or merge and is left out, and a row inside a closed directory is
never acted on. `o`, in help and the palette, edits the source without applying
it. Apply all stays in Drift.

Three more keys are Files' own, also in help and the palette. `c` changes how
chezmoi treats an entry, or every selected one: a picker shows what each is now
(private, readonly, executable, empty, template, encrypted, create or exact;
for a script, when it runs), and a preview follows. `exact` isn't offered while
the directory holds a pipe or a socket, which would leave chezmoi stuck. Only
the source changes, and the preview warns when the next apply would delete
files, or when removing encryption puts contents in the repo in clear text. `X`
destroys an entry: it deletes it from your home directory, the source and
chezmoi's state, once you type `destroy`. Other machines keep their copy. A
directory holding anything chezmoi doesn't manage is refused, naming what is in
the way.

`i` ignores an entry, or every selected one: it adds a rule to `.chezmoiignore`
after a preview, and chezmoi leaves the entry alone from then on. Your file and
its source both stay. A rule that chezmoi rejects or that has no effect is
taken back out.

chezmoi's own files (`.chezmoiignore`, `.chezmoiexternal.*`, `.chezmoidata`,
`.chezmoitemplates` and the rest) are in a `chezmoi` group at the top of the
tree. `e` opens one in your editor; when you close it, cheztui checks that
chezmoi can still read its source, then commits that file, and pushes it, if
chezmoi is set to. An edit that breaks chezmoi is kept but not committed, and
the group stays usable so you can put it right.

`6` switches to the Adopt view: what chezmoi doesn't manage yet under
`adopt.roots`, as a tree. `→` opens a directory, leaving out what chezmoi
ignores, and the detail shows a file's contents, masked as elsewhere. `a` adds
the entry, or every selected one, in one commit: a picker offers the flags they
can all take (template, encrypt, create, exact, follow), and the preview warns
about a secret chezmoi finds, or a file `secrets.always_mask` covers that would
go in unencrypted. An entry reached through a symlinked directory is left out,
and `exact` isn't offered for a directory holding a pipe or a socket: either
would leave chezmoi stuck. `i` ignores the entry instead. The view scans only while it
is showing; `g` scans again.

`X`, in help and the palette, is for something no machine should keep: it adds a
rule to `.chezmoiremove`, and every machine deletes its copy on its next apply, a
directory with everything in it. Nothing is deleted yet: here the entry moves to
Drift, where applying it deletes it, and apply all leaves it unticked. chezmoi's
own source is never taken. To change your mind, take the rule out of
`.chezmoiremove` with `e` in the Files view.

Under the tree are the ignore rules in effect on this machine, each with the
`.chezmoiignore` it comes from. `u` takes one out, or every selected one, after a
preview; what it hid is then managed, or listed as unmanaged, again. A rule that
a template computes, that is there twice, or whose line keeps a template from
joining two others is left out: edit the file instead. For the same reason, neither
`i` nor `X` adds to a file whose template ends in an action that trims what
follows it, such as `{{ end -}}`.

### Scripted edits

`edit` takes one managed regular file and a JSON ops spec (a file, or `--ops -`
for stdin). It refuses drift unless `--allow-drift` is given, and refuses a
configured chezmoi `edit.command`. Templates are edited as source text;
encrypted and `always_mask` diffs are hidden unless `--reveal` is passed.
With chezmoi auto-commit on, a dirty source tree blocks the edit; with it
off, stray files produce a warning. See [spec §8](docs/spec.md#8-cheztui-edit-and-the-agent-skill)
for the ops reference, refusals and JSON contract.

`add` takes one unmanaged file or directory, with `--template` and `--encrypt`
when needed. It previews the addition and refuses managed paths or directories
containing managed entries, so adoption cannot overwrite an existing source. It
also refuses a path reached through a symlinked directory, which chezmoi can't
add, and one a `.chezmoiremove` rule deletes, or inside a directory one deletes.

## Agent skill

`skills/cheztui/SKILL.md` teaches coding agents to check what drifted and edit
chezmoi-managed files through cheztui's `--json` CLI. The repo is also a
Claude Code plugin marketplace:

```
/plugin marketplace add johnfoland/cheztui
/plugin install cheztui@cheztui
```

Or copy `skills/cheztui` into your agent's skills directory.

## Development

```sh
uv sync
make check            # ruff, ty and pytest, as CI runs them
uv run cheztui        # the dev install
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the layout and the release process.
Outside pull requests aren't taken yet; [issues](https://github.com/johnfoland/cheztui/issues)
and bug reports are welcome.

## License

MIT; see [LICENSE](LICENSE).
