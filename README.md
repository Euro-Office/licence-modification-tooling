# licence-modification-tooling

Generates the AGPL §5(a) / ONLYOFFICE Term 2 modification record (`MODIFICATIONS.txt`) for the
Euro-Office DocumentServer components. `configs/` maps our repositories to their upstream
baselines.

Each repository commits only a short note as `MODIFICATIONS.txt` (`--note`): the ONLYOFFICE
sentence, the pointer to `LICENSE`, the link to the git history and that release packages ship
the full dated record. It never changes, so no commit has to update it. Release builds generate
the full record and ship it instead (see CI).

## Usage

The record, written to stdout, `-o` or compared with `--check`:

```sh
python3 -m modrecord --repo <component checkout> --config configs/<component>.conf \
    --ref origin/main [--note] [-o MODIFICATIONS.txt | --check MODIFICATIONS.txt] \
    [--upstream-refs 'refs/remotes/onlyoffice-upstream/*' --upstream-refs 'refs/upstream-tags/*']
```

Needs Python 3.9 or later (3.11 for the header gates on a repository with a `REUSE.toml`, read with `tomllib`) and git 2.42 or later (2.36 for `--remerge-diff`, 2.39 for `patch-id --verbatim`, 2.42 for `cat-file -Z` in the header gates); nothing else. Global and
system git config are ignored, and output-shaping settings are pinned. Remerge-diff output
depends on git's merge machinery, so pin the git version wherever `--check` runs; the
2026-09-30 records were made with git 2.55.0.
`--upstream-refs` checks that the configured baselines are exactly the last merged upstream
commits. Run it whenever upstream history is available. `--check` exits 1 when the file differs; it and `-o` refuse a symlink (exit 2). With `--note` it writes or checks the
committed note instead, from the config alone (`record.name`, and the history link derived from
`record.commitUrlBase`); its `Modifications to <name>` line keeps `combine-modifications.sh` working
on notes in non-release builds. To fetch upstream tags without colliding with our own, use
`git fetch --no-tags <upstream> '+refs/tags/*:refs/upstream-tags/*'`.

The record needs the upstream reference tags, which our repositories carry, to classify `-x`
picks; without them a clean pick of upstream-authored code stops the run. Fetch them with
`git fetch origin 'refs/tags/upstream/*:refs/tags/upstream/*'`.

Tests: `python3 -m unittest discover -s tests -t .`. Set
`MODRECORD_REAL_REPOS=<DocumentServer checkout>` to also run the checks against real history
(pinned to each submodule's `main` as of 2026-10-06), and `MODRECORD_SDKJS_PILOT=<worktree>` for
the sdkjs 9.4 merge pilot.

## Rebuilding a licence branch

```sh
./relicence.sh [--fetch] <repo> [<checkout>]   # checkout default: ~/repos/euro-office/<repo>-licence-9.4
```

Resets `licence/9.4` to the default branch, cherry-picks `licence/9.4-manual` (upstream licence
picks, one-off fixes, `REUSE.toml`, hand-fixed headers, packaging), commits the stamp and
the `MODIFICATIONS.txt` note, then runs the gates and `--note --check`, and generates the full
record once to stdout, so a config that no longer fits fails here and not at the release. Pin and
bases per repo are in `relicence.conf`. The stamp commit gets a new hash on every run (signed
commits); the note doesn't change.

## Header gates for an upstream merge

```sh
python3 -m modrecord.headers --repo <checkout> --pin <upstream commit merged or picked> \
    --base <upstream commit we forked from> [--base ...] [--ref HEAD] \
    [--upstream-refs '<ref glob>' ...] [--allow '<git glob>' ...] [--exclude '<git glob>' ...] \
    [--stamp]
```

- **Retention (Term 1):** every line of each upstream header at the pin survives in the ref. Headers in `/* */`, `//`, `#` and `<!-- -->` style are recognised, after any BOM, shebang or DOCTYPE. The marker on a preprocessor line (`#define`, `#include`, ...) doesn't make one. Lines we add alongside are allowed.
- **Removed clauses:** default phrases "Pursuant to Section 7(b)" and "Pursuant to Section 7(e)", which are the sentence openings because both sentences wrap. Any file carrying one that the pin doesn't also carry fails, unless it's listed with `--allow`. Hits the pin carries too are reported as "upstream" and go to a person.
- **Licence file:** the root licence files must be exactly the pin's, byte for byte.
- **Notice:** a file needs a notice only if one of our commits changed it. Ours is every commit reachable from the ref and from none of the `--base`s, except a clean upstream pick: a commit with a `(cherry picked from commit <sha>)` line where `<sha>` is reachable from an upstream ref (`--upstream-refs`, default `refs/tags/upstream/*` and `refs/upstream-tags/*`) and the `git patch-id --verbatim` of its `-U0` diff equals the pick's, so a pick we re-indented counts as ours. The comparison is per path: a pick of an upstream commit counts as ours only in the paths whose part of the diff differs from the source's part for the same path (conflict edits, adaptations, paths the source doesn't touch), so a conflict resolved in one file leaves the pick's other files upstream's. A picked merge (`cherry-pick -m 1 -x`) is compared by its diff against its first parent. A pick from our own branches counts as ours. A pick whose source is missing from the repository counts as ours, with a warning on stderr: usually it was picked from a contributor branch we don't have, and if it is upstream's, fetching upstream turns it back into a clean pick. A commit counts only if it changes a file beyond the upstream header, our own block lines and blank lines at the top, so restoring upstream's header or adding our block doesn't count, while a change to an include guard, `#include`, `#define`, CSS `#id` rule or `///` directive does. Merges count with what `--remerge-diff` shows (unmasked). Each commit starts from what was ours at its parent, and a merge from the union of its parents', so the result doesn't depend on the order branches are walked in. A later rename, ours, a picked upstream one or one a merge brought in from another side, carries the path along, and a delete drops it on its own line of history only. A path ours renamed and then rewrote below git's similarity threshold is still a changed upstream file, not a new one. Then one `git diff -M -C -C` from the pin to the ref sorts the files we changed:
  - *Changed*, *renamed* or *copied* out of a pin file, or present at the base: our block must follow the upstream header, in its comment style, or open the file (after BOM, shebang, DOCTYPE or Dockerfile parser directives) if it has no upstream header. `--stamp` takes the line ending from the line where it inserts. A copy must also keep the source's upstream header.
    ```
    /*
     * SPDX-FileCopyrightText: Euro-Office contributors
     * Modified by Euro-Office contributors, see MODIFICATIONS.txt
     */
    ```
  - *New*, with no source in the pin or the base: `SPDX-License-Identifier: AGPL-3.0-only` and `SPDX-FileCopyrightText: Euro-Office contributors` in the comments at the top. A year or range before the name (`2026 Euro-Office contributors`) counts too.
  - *Exempt*: files that can't hold a comment (JSON, locale data, images, binaries, symlinks). A file can hold one if it has an upstream header or a known extension (`STYLES` in `modrecord/headers.py`). A known extension on an XML file (`<?xml` first, like Qt Linguist `.ts`) takes `<!-- -->`. The record covers the rest.
  - *Other licence*: a file new to the pin whose top comments, outside the upstream header, name a licence other than `AGPL-3.0-only` (an org-template MIT workflow, a test under `AGPL-3.0-or-later`) gets nothing. A new file with our pair there counts as new and done, even if a later comment names the marker.

The pin doesn't have to be an ancestor of the ref: every gate compares the two trees, never
history. When we cherry-pick (`-x`) upstream's licence and header-rewrite commits instead of merging,
pass the upstream tip after all licence picks as `--pin` (for server, after the LICENSE rename),
or the licence-file gate fails. Files in the ref that the pin doesn't have but that carry an
upstream (Ascensio) header are listed as "upstream files not at the pin" (deleted upstream since,
or not picked yet). If one of our commits changed one, it needs our block like any other upstream
file we changed. A removed-clause phrase in such a file still fails, since the pin doesn't carry it.

`--base` and the pin are separate on purpose. The pin only feeds retention, the removed clauses and the licence file. The base decides what is ours, so a file that only upstream changed between the base and the pin needs no notice. Repeat `--base` for a repository with several fork lineages (server: the old upstream base and our merged 9.3.1 copy). Each `--base` must be an ancestor of the ref and reachable from an `--upstream-refs` ref, or the gate exits 2: a wrong base would silently exempt everything it reaches. A base that is our own copy of upstream (server's 9.3.1) needs a ref under one of those globs, for example `git update-ref refs/upstream-tags/9.3.1-copy <sha>`.

`--base none` is for a repository that shares no history with upstream (DocumentServer), so there
is no base to tell our commits from upstream's: every file is ours and needs the SPDX pair, except
files copied from upstream. Those need our block instead: files carrying an upstream header, and
files a `REUSE.toml` annotation gives Ascensio's copyright with `precedence = "aggregate"` (a
modified upstream file with our notice in the file; the annotation supplies upstream's copyright
and licence, which a headerless file lacks). Such annotations are checked, not excluded, also where
the stamp has no comment style (`.conf`, Dockerfiles), and one naming no file fails. Other
annotations (an unchanged upstream copy with Ascensio's copyright alone, generated or vendored
files) are excluded as usual. Retention, removed clauses and the licence file still compare with
the pin, upstream's tag whose licence we picked.

`--config configs/<repo>.conf` reads its `headers.keepHeader = <path> <upstream tag or commit>` lines: files outside the pin that keep the header of their last upstream version, from before the 9.4 relicensing (upstream deleted or moved them, or we keep a copy upstream dropped). Those exact paths may carry a removed-clause phrase; instead their header must equal that version's (our block after it is fine), the path must be outside the pin and in the ref, and the version must be reachable from an `--upstream-refs` ref (exit 2 otherwise). No globs: every other file with a phrase still fails. `relicence.sh` passes it; the CI action must too.

`--allow` takes git globs for paths a person has cleared: they may carry a removed-clause phrase and need no notice (third-party code, for example).

`--stamp` writes the missing blocks into the working tree of `--repo` (only with `--ref HEAD`), then exits 1 if a gate it can't fix (retention, removed clauses, licence file, a copy without its upstream header) still fails, 0 otherwise, 2 on error. It only adds lines, never changes an existing one, skips `--allow` paths, and a second run changes nothing. Review and commit the result, then run the gate again.

Exit codes: 0 pass, 1 a gate failed, 2 error. Output is counts and paths only, never file contents.

`--github` (CI) also prints one GitHub Actions `::error file=<path>::` annotation per failing path, so
the PR shows each problem on its file. A file carrying a removed-clause phrase gets a hint: an
upstream pick re-added a file the licence PR removed (`git rm` it again), or the pre-9.4 header
came back (take the pin's).

## CI

Every component repo runs the gate on pull requests and pushes to its default branch through
the composite action `Euro-Office/.github/actions/licence` (`mode: gate`), which checks out this
repository anonymously at a pinned commit and takes pin and bases from `relicence.conf` by
repository name, and checks that `MODIFICATIONS.txt` is the note (`--note --check`). Fork pull
requests run it too.

Release: DocumentServer `release.yml` and DesktopEditors `build.yml` (tags only) run `mode:
record`, which clones each listed submodule with full history, writes its full record over the
committed note and uploads them as the artifact `licence-records`. The build jobs download it
over the checkout before the Docker bakes, so `combine-modifications.sh` (document-server-package,
desktop-apps) combines full records into the shipped `MODIFICATIONS.txt`. Builds without the
artifact (nightly, pull requests) combine the notes.

DocumentServer shares no history with upstream: its record baseline is its own README-only root
commit, and `relicence.conf` gives it `none` as the base (see the gates below).

`--exclude` takes git globs (`**` crosses directories). They go into git's own pathspec as `:(exclude,glob)`, so git never opens excluded files. A plain `:!dir/*/x` exclude silently matches nothing. Excluded paths skip every gate, retention included, and are never stamped.

**REUSE.toml is the one place for excludes.** The `[[annotations]] path` globs of the ref's `REUSE.toml` are added to `--exclude`: a file whose licence is declared there is never stamped or gated, retention included. REUSE's `**` crosses directories wherever it stands (`src/**.js`), so it is read as git's `src/**/*.js`. A glob that matches every file (`**`) or an annotation that isn't a table with a string or list `path` is an error (exit 2): the gates would check nothing. Annotate vendored third-party code (desktop-sdk CEF, core POLE and AGG), editor modules rewritten by Euro-Office (web-apps mobile), generated files and files the tool can't comment (`.ps1`, `.iss`, `.spec`, ...), each with its real licence and copyright. Not `Common/3dParty/**` in core as a whole: it holds our `nc-build.py`/`nc-fetch.sh` scripts, Ascensio's own code without a header (`html/css`, `hunspell/wasm`, `md`) and files with an upstream header (`hunspell/test/main.cpp`, `openssl/common/common_openssl.{cpp,h}`, `openssl/test/main.cpp`), which must stay checked.

## What goes in the record

- **The ONLYOFFICE notice first:** the record opens with "This program is based on the original
  ONLYOFFICE software developed by Ascensio System SIA." and points to `LICENSE` for the terms.
- **Every non-merge commit ahead of the baseline**, with its author date, full SHA, subject and
  commit URL. Commits that change only the record file are left out, because otherwise a
  committed record lists its own commit and never converges.
- **Changes made inside merges.** Any merge with a non-empty `git show --remerge-diff` gets its
  own entry, listing the paths it changed. A conflict resolution in an upstream merge counts too.
  `git diff-tree --cc` is not a substitute: on core `196f0abed1` it hid one of the merge's two
  own changes.
- **Upstream merges** are classified by ancestry: a parent that is outside our history and not
  already contained in the other parent. They are never classified by subject.
- **Commits authored upstream** and applied on top of the baseline (the 9.3.x hotfix copies)
  go in a separate block: clean `-x` picks of commits reachable from `--upstream-refs` (default
  as for the notice gate) by patch-id, when the source is fetched, and the commits listed in
  `upstream.authored`. A listed pick is upstream's as a whole, conflict edits included, so list
  only picks the tooling can't classify (its source isn't upstream's or isn't fetched), by the
  source SHA (the `cherry picked from` line), which survives a rebase-merge of the licence PR;
  our own SHA works too. A commit whose author domain is listed in
  `upstream.authorDomain` but which isn't classified stops the run. List such a commit that is
  our own change, not a pick (contributed to our repository directly), in `upstream.ours` by our
  SHA once it is on the branch (a rebase-merge changes it): it is recorded as one of our entries.
  A listed SHA must be a non-merge commit ahead of the baseline and may not also be in
  `upstream.authored`. The `upstream.authored`
  commits keep one entry each. A pick of an upstream commit that isn't clean is classified per
  path as in the notice gate: if some paths differ from the source's, it is our entry "conflict
  resolution while cherry-picking upstream <source>", dated when the pick was committed and
  listing only those paths, never grouped; if none do (it left some of the source's paths out), it keeps an
  entry of its own in this block. Clean picks get one line per batch: the clean picks one
  first-parent merge of the ref brought in, or a run of clean picks committed directly on the
  first-parent line (an adapted pick or our own commit ends the run). The line gives the date the
  batch landed (the committer date of its newest first-parent commit), the count, our range as
  `<first>^..<last>` (read as "the clean picks in it": the range also holds entries listed
  elsewhere in the record, such as adapted picks, and commits that change nothing beyond the
  record file, a merge counted by `git show --remerge-diff`),
  the upstream URL and the earliest-created upstream tag holding every source (never a branch or
  remote `HEAD`, which move with every fetch), named after the glob's fixed prefix (`refs/tags/upstream/v10.0.0` is `v10.0.0`). A batch whose range holds
  other clean picks or upstream commits (brought in by merging a branch that merged upstream), or
  whose sources no single upstream tag holds, is listed per commit.
- **Asset paths** (non-code, per `asset.pattern`) are listed under each entry. Above
  `asset.groupAbove` paths, an entry groups them by status and directory, shortening directories
  until there are at most that many groups. Groups are recursive and disjoint: a group nested in
  another of the same status joins the outer one, so a group is every path of its status under
  `dir/`, as `git show --name-status <hash> -- dir/` (with `--remerge-diff` for a merge) lists
  them. It says `all N files under dir/` when that is every asset file there, or
  `N of M files under dir/`, with M counted in the commit's tree, or for deletions in its
  parent's tree (the union of both parents' trees for a merge). A rename or copy group adds
  `from <old dir>/`, the common directory of the old paths, since `git show -- dir/` alone
  shows them as additions. Likewise `git show -- dir/` alone shows a path renamed into `dir/` as an
  addition and one renamed out of it as a deletion, so add the entry's rename and copy group
  directories and their `from` directories to check an `A` or `D` group. The other paths of merge entries are grouped the same way, counted
  against the non-asset files.
- **No personal data.** Merge subjects are replaced with a fixed text plus the PR number. Any
  author or committer name, email or handle from the commit range that appears in a subject is
  replaced with `[person]`, and so is any `@handle`, whoever it names; an npm scope (`@types/node`)
  and an email address are left alone. Only a name of someone who never committed in the range
  can't be caught this way. A subject quoting `@param`, `@media` or `@2x` loses that word too: the
  safe direction.
- **History before a cut.** `record.historyBefore = <sha>` leaves out everything reachable from that
  commit, for a repository whose earlier history isn't a fork of the baseline. On server it is the
  tip of the imported copy of the old upstream lineage (an ONLYOFFICE commit), the first parent of
  the 9.3.1 re-import merge. The record says that this history is in the repository's git history. The cut also counts as ours when classifying the re-import merge's parents.

## Invariants

- Every byte of output is a function of the tree and the config: no clock, no remote URL, no
  local branch name. The commit URL base comes from `record.commitUrlBase`. The one exception is
  `--upstream-refs`: which picks count as clean, and the ref a pick batch names, depend on the
  upstream refs fetched, so run `--check` with the same refs.
- The baseline is the LAST merged upstream commit, not the fork point.
- The order is stable (`--date-order --reverse`) and hashes are full.
- If an entry predates the baseline, the header must explain why. With upstream merges, it states
  that such entries were written on an earlier base and later merged or rebased onto it. With
  `record.reappliedDate`, it dates the replay. With neither, the run stops.

## Not done

- The DocumentServer aggregate, built from each submodule's record at the pinned SHA.
- REUSE.toml generation.
- `patch-id` derivation for `server`, which is needed only if its re-imported ancestry survives
  the uplift.

## Licence

AGPL-3.0-only, see [LICENSE](LICENSE). Copyright Euro-Office contributors.
