"""Turn a Record into the text that ships. Every byte is a function of the Record and the Config."""
import posixpath
from collections import defaultdict

from .collect import is_asset

FORMAT_VERSION = 4
RULE = "-" * 70
INDENT = " " * 12

OPENING = ["This program is based on the original ONLYOFFICE software developed by Ascensio System SIA.",
           "See LICENSE for the licence terms.", ""]

EARLY_ENTRIES = ("Entries dated before the baseline were written on an earlier upstream base and "
                 "later merged or rebased onto it.")


def render_note(cfg):
    """The committed MODIFICATIONS.txt: stable, so no commit has to update it. Release builds ship
    the full record (render) instead. "Modifications to" keeps combine-modifications.sh working."""
    history = cfg.commit_url_base.rstrip("/").rsplit("/", 1)[0] + "/commits"
    return "\n".join(OPENING + [
        "Modifications to %s" % cfg.name,
        "The modifications made by the Euro-Office contributors are listed, with their dates, in the",
        "git history: %s" % history,
        "Release packages ship the full dated record as MODIFICATIONS.txt.",
    ]) + "\n"


def render(record, cfg):
    out = OPENING + ["Modifications to %s" % cfg.name,
           "Format: v%d. Date, commit, subject; oldest first in history order; dates are authoring "
           "dates, except on batch lines of clean upstream picks, which carry the landing date. Asset "
           "paths an entry changes follow it; merge entries also list the other paths they changed. "
           "Above %d paths, they are grouped by status and directory, recursively: a group is every "
           "path of that status and kind (asset or not) under <dir>, as git show --name-status "
           "[--remerge-diff] <hash> -- <dir> lists them; \"N of M files\" means M files of that kind "
           "are under <dir> after the commit, or for D before it (in either parent of a merge). "
           "An R or C group names the common directory of the old paths after \"from\"; add it to "
           "the pathspec to see the renames. With only <dir> in it, git shows a path renamed into <dir> "
           "as A and one renamed out of it as D, so add the entry's R and C group directories and "
           "their \"from\" directories to check an A or D group." % (FORMAT_VERSION, cfg.asset_group_above)]
    # The record must never silently disagree with the commit it cites.
    if record.merge_entries:
        out.append("Merge entries carry a fixed description, not the merge commit's own subject.")
    if record.pick_entries:
        out.append("A \"conflict resolution while cherry-picking upstream <source>\" entry is dated when the "
                   "pick was committed and lists the paths whose part of the git show -U0 diff differs from "
                   "the source's by git patch-id --verbatim (against the first parent for a picked merge), "
                   "never grouped. The pick's other paths are upstream's.")
    if record.redacted:
        out.append("Some subjects are redacted: [person] marks a removed name or handle.")
    out.append("")
    out += cfg.notice
    for sha, date in record.baselines:
        out.append("Baseline: %s at %s (%s)" % (cfg.upstream_url, sha, date))
    out.append("Commit details: %s<hash>" % cfg.commit_url_base)
    if cfg.tree_identical:
        out.append("The baseline's tree is identical to ONLYOFFICE %s (%s)." % cfg.tree_identical)
    newest = max(d for _, d in record.baselines)
    if cfg.reapplied_date:
        out.append("Changes re-applied onto this baseline on %s; entry dates are the original "
                   "authoring dates." % cfg.reapplied_date)
    elif any(e.date < newest for e in record.entries):
        out.append(EARLY_ENTRIES)
    if cfg.history_before:
        out.append("History before %s is in this repository's git history and not listed here."
                   % cfg.history_before)
    out.append("Covers: every change in this tree since the baseline, except commits that change "
               "only this file.")

    if record.upstream_merges:
        out += ["", "Upstream merges:"]
        for m in record.upstream_merges:
            merged = ", ".join("%s (%s)" % p for p in m.upstream_parents)
            out.append("%s  %s  merged upstream %s" % (m.date, m.sha, merged))

    out += ["", RULE, ""]
    for e in record.entries:
        out += _entry(e, cfg)

    if record.upstream_authored or record.pick_batches:
        out += ["", RULE, "", cfg.upstream_authored_heading]
    if record.upstream_authored:
        out.append("")
        for e in record.upstream_authored:
            out += _entry(e, cfg)
    if record.pick_batches:
        out += ["", "Clean -x picks of upstream commits, one line per batch (the picks one merge brought "
                "in, or a run of picks committed directly), dated when the batch landed. Picks with "
                "conflict edits or adaptations are listed above as our own changes. A pick is clean when "
                "its \"(cherry picked from commit <sha>)\" source is upstream and git patch-id --verbatim "
                "of both git show -U0 diffs (against the first parent for a picked merge) matches. A "
                "range <first>^..<last> holds the batch's clean picks plus entries listed elsewhere "
                "here and commits that change nothing beyond this file (a merge counts by git show "
                "--remerge-diff).", ""]
        for b in record.pick_batches:
            out.append("%s  %d clean pick%s in %s^..%s from %s %s" % (
                b.date, len(b.shas), "" if len(b.shas) == 1 else "s", b.first, b.last, cfg.upstream_url, b.source_ref))
    return "\n".join(out) + "\n"


def _entry(e, cfg):
    # One link pattern in the header, not one URL per entry: the record grows with every commit,
    # and the URL is convenience; the date and full SHA are the evidence.
    lines = ["%s  %s  %s" % (e.date, e.sha, e.subject)]
    limit = float("inf") if e.ungrouped else cfg.asset_group_above
    for text in _grouped(e.assets, limit, e, lambda p: is_asset(p, cfg)):
        lines.append(INDENT + "asset " + text)
    for text in _grouped(e.changed, limit, e, lambda p: not is_asset(p, cfg)):
        lines.append(INDENT + "changed " + text)
    return lines


def _grouped(paths, limit, e, kind):
    if len(paths) <= limit:
        return ["%s %s" % sp for sp in paths]
    # Thousands of paths (a sprite removal, a recompression) would bury the record. Group by
    # status and directory, shortening directories until the entry fits, and say how many files
    # of that kind the directory holds, so a group is exact without listing it.
    depth = max(p.count("/") for _, p in paths)
    while True:
        groups = defaultdict(list)
        for status, path in paths:
            parts = path.split("/")[:-1][:depth]
            groups[(status, "/".join(parts) + "/" if parts else "")].append(path)
        if len(groups) <= limit or depth == 0:
            break
        depth -= 1
    # A group means everything under its directory, so a group nested in another of the same
    # status joins the outermost one. A single path stays a path line and takes in nothing.
    targets = sorted((k for k, m in groups.items() if len(m) > 1), key=lambda k: (len(k[1]), k))
    folded = defaultdict(list)
    for (status, d), members in groups.items():
        into = next((t for t in targets if t[0] == status and d.startswith(t[1])), (status, d))
        folded[into] += members
    lines = []
    for (status, d), members in sorted(folded.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        if len(members) == 1:
            lines.append("%s %s" % (status, members[0]))
            continue
        tree = e.trees[0] if status == "D" else e.trees[1]
        total = sum(1 for p in tree if p.startswith(d) and kind(p))
        exts = sorted({p.rsplit(".", 1)[-1].lower() if "." in p.rsplit("/", 1)[-1] else "(none)" for p in members})
        count = "all %d" % total if len(members) == total else "%d of %d" % (len(members), total)
        source = ""
        if status in "RC":
            old = posixpath.commonpath([posixpath.dirname(e.renamed_from[p]) for p in members])
            source = " from %s" % (old + "/" if old else "./")
        lines.append("%s %s files under %s%s (%s)" % (status, count, d or "./", source, ", ".join(exts)))
    return lines
