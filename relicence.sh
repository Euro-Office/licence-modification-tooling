#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# SPDX-FileCopyrightText: Euro-Office contributors

# Rebuilds licence/9.4 in a checkout of <repo>: the default branch, the
# commits of licence/9.4-manual (cherry-picked, reused as they are while the
# default branch hasn't moved), the stamp and the MODIFICATIONS.txt note, then
# runs the header gates, checks the note and generates the full record once.
# Default branch, pin and bases come from relicence.conf. --fetch updates the
# default branch and the upstream tags from origin first; licence/9.4-manual
# is always the local branch.
set -eu
usage() { echo "usage: $0 [--fetch] <repo> [<checkout>]" >&2; exit 2; }
fetch=
[ "${1:-}" = --fetch ] && { fetch=1; shift; }
[ $# -ge 1 ] && [ $# -le 2 ] || usage
repo=$1
dir=${2:-$HOME/repos/euro-office/$repo-licence-9.4}
tool=$(cd "$(dirname "$0")" && pwd)
line=$(awk -v r="$repo" '$1 == r' "$tool/relicence.conf")
[ -n "$line" ] || { echo "error: $repo is not in relicence.conf" >&2; exit 2; }
set -- $line
branch=$2 pin=$3
shift 3
bases=
for b; do bases="$bases --base $b"; done

g() { git -C "$dir" -c rerere.enabled=false "$@"; }
commit() { g commit -q -s "$@" --trailer "Assisted-by: ClaudeCode:claude-opus-5-5"; }
py() { (cd "$tool" && python3 -m "$@"); }

fail() { echo "error: $*" >&2; exit 1; }

[ "$(g rev-parse --show-toplevel 2>/dev/null)" = "$(cd "$dir" 2>/dev/null && pwd -P)" ] || fail "$dir is not the top of a checkout"
[ -z "$(g status --porcelain)" ] || fail "$dir has uncommitted changes"
[ -z "$fetch" ] || g fetch origin "+refs/heads/$branch:refs/remotes/origin/$branch" '+refs/tags/upstream/*:refs/tags/upstream/*'
for ref in "origin/$branch" licence/9.4-manual; do
  g rev-parse -q --verify "$ref^{commit}" >/dev/null || fail "$ref is missing in $dir"
done
if old=$(g rev-parse -q --verify licence/9.4); then
  g branch -f licence/9.4-prev "$old"
  echo "licence/9.4 was $old, kept as licence/9.4-prev"
fi
g checkout -q -B licence/9.4 "origin/$branch"
g cherry-pick --ff "origin/$branch..licence/9.4-manual"
# A case-insensitive filesystem drops files on the way (server: LICENSE next to license/).
g reset -q --hard

py modrecord.headers --repo "$dir" --pin "$pin" $bases --config "configs/$repo.conf" --stamp
g add -u
g diff --cached --quiet || commit -m 'chore(license): add Euro-Office notices to files we changed' \
  -m "Stamped with licence-modification-tooling $(git -C "$tool" rev-parse --short HEAD) (relicence.sh)."
# The committed file is the note; release builds generate the full record (mode: record).
py modrecord --repo "$dir" --config "configs/$repo.conf" --note -o "$dir/MODIFICATIONS.txt"
g add -f MODIFICATIONS.txt
g diff --cached --quiet || commit -m 'chore(license): add MODIFICATIONS.txt'

py modrecord.headers --repo "$dir" --pin "$pin" $bases --config "configs/$repo.conf"
py modrecord --repo "$dir" --config "configs/$repo.conf" --note --check "$dir/MODIFICATIONS.txt"
# What a release would ship: fails here, not at the release, if the config no longer fits.
py modrecord --repo "$dir" --config "configs/$repo.conf" --ref HEAD >/dev/null
echo "licence/9.4 is $(g rev-parse HEAD)"
