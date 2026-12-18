"""Decide what the record contains. No formatting here; render.py owns that."""
import codecs
import fnmatch
import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Tuple

from .gitio import GitError

SEP = "\x1f"
# Committer identities of GitHub's web merges, not people.
SERVICE_IDENTITIES = {"github", "noreply@github.com", "web-flow"}
PR_NUMBER = re.compile(r"^Merge pull request (#\d+)\b")
# Protected tags we push into every repo, and upstream tags fetched with --no-tags.
DEFAULT_UPSTREAM_REFS = ["refs/tags/upstream/*", "refs/upstream-tags/*"]
PICKED = re.compile(r"^\(cherry picked from commit ([0-9a-f]{40})\)$", re.MULTILINE)
DIFF_MARK = re.compile(rb"\n(diff --git|commit) ")  # not ^ with MULTILINE: 10x slower on big diffs
RENAMED_TO = re.compile(rb"^(?:rename|copy) to (.*)$", re.MULTILINE)


class RecordError(RuntimeError):
    pass


@dataclass
class Entry:
    date: str
    sha: str
    subject: str
    assets: List[Tuple[str, str]] = field(default_factory=list)
    changed: List[Tuple[str, str]] = field(default_factory=list)  # merge and pick conflict entries only
    # (paths before, paths after): the parents' trees and the commit's, read only when the entry has
    # more paths than asset.groupAbove, so a group line can say how many files its directory holds.
    trees: Optional[Tuple[FrozenSet[str], FrozenSet[str]]] = None
    renamed_from: Dict[str, str] = field(default_factory=dict)  # R and C paths: new -> old
    # A pick conflict entry lists some of the commit's paths, so a group would claim the others too.
    ungrouped: bool = False


@dataclass
class PickBatch:
    date: str  # committer date of the first-parent commit that landed the batch
    first: str
    last: str
    shas: List[str]
    source_ref: str  # the earliest upstream ref holding every source, as upstream names it


@dataclass
class UpstreamMerge:
    date: str
    sha: str
    upstream_parents: List[Tuple[str, str]]  # (sha, date)


@dataclass
class Record:
    baselines: List[Tuple[str, str]]  # (sha, date)
    entries: List[Entry]
    upstream_merges: List[UpstreamMerge]
    upstream_authored: List[Entry]
    redacted: bool = False  # some subject no longer matches its commit
    merge_entries: bool = False
    pick_batches: List[PickBatch] = field(default_factory=list)
    pick_entries: bool = False  # some entry is the conflict edits of an upstream pick


@dataclass
class _Commit:
    sha: str
    parents: List[str]
    date: str
    committed: str
    email: str
    identities: List[str]
    subject: str
    changes: List[Tuple[str, str]]
    renamed_from: Dict[str, str]


def collect(git, cfg, ref, upstream_refs=DEFAULT_UPSTREAM_REFS):
    baselines = _resolve_baselines(git, cfg, ref)
    before = [cfg.history_before] if cfg.history_before else []
    commits = _commits(git, ref, [b for b, _ in baselines] + before)
    ours = {c.sha for c in commits} | set(before)  # the cut is our history, not an upstream parent
    redact = _redactor({i for c in commits for i in c.identities})
    # upstream.authored names our commit or, so that it survives a rebase, its -x pick source.
    listed = set(cfg.upstream_authored)
    sources = pick_sources(git, ref, [b for b, _ in baselines])
    authored = {c.sha for c in commits if len(c.parents) == 1 and (c.sha in listed or sources.get(c.sha) in listed)}
    every, clean_paths = {}, {}
    picked, _ = upstream_picks(git, ref, [b for b, _ in baselines], upstream_refs,  # missing: the list decides
                               every=every, clean_paths=clean_paths)
    missing = listed - authored - {sources[c] for c in authored if c in sources}
    if missing:
        raise RecordError("upstream.authored lists commits that are not non-merge commits "
                          "ahead of the baseline: %s" % ", ".join(sorted(missing)))
    ours_listed = set(cfg.upstream_ours)
    missing = ours_listed - {c.sha for c in commits if len(c.parents) == 1}
    if missing:
        raise RecordError("upstream.ours lists commits that are not non-merge commits "
                          "ahead of the baseline: %s" % ", ".join(sorted(missing)))

    entries, merges, upstream_entries = [], [], []
    redacted = pick_entries = False
    kept = set()  # upstream picks listed one by one, not clean
    for c in commits:
        if len(c.parents) > 2:
            raise RecordError("%s is an octopus merge; remerge-diff cannot describe it" % c.sha)
        if len(c.parents) == 2:
            outside = _upstream_parents(git, c.parents, ours)
            changes, renamed_from = _remerge_changes(git, c.sha)
            if outside:
                merges.append(UpstreamMerge(c.date, c.sha, [(p, _date(git, p)) for p in outside]))
            if changes and not _only_record(changes, cfg):
                subject = ("conflict resolution while merging upstream" if outside
                           else _merge_subject(c.subject))
                assets = _assets(changes, cfg)
                rest = sorted(set(changes) - set(assets), key=lambda sp: (sp[1], sp[0]))
                entries.append(Entry(c.date, c.sha, subject, assets, rest, _trees(git, c, cfg, assets, rest),
                                     renamed_from))
            continue
        if _only_record(c.changes, cfg):
            continue
        subject = redact(c.subject)
        redacted = redacted or subject != c.subject
        assets = _assets(c.changes, cfg)
        entry = Entry(c.date, c.sha, subject, assets, trees=_trees(git, c, cfg, assets),
                      renamed_from={p: o for p, o in c.renamed_from.items() if ("R", p) in assets or ("C", p) in assets})
        if c.sha in authored or c.sha in picked:
            upstream_entries.append(entry)
            continue
        if c.sha in every:
            # Upstream's in every path whose diff is the source's; the other paths are our conflict edits.
            edited = [(s, p) for s, p in c.changes if p not in clean_paths[c.sha]]
            if not edited:  # some of the source's paths left out, the rest as upstream wrote it
                upstream_entries.append(entry)
                kept.add(c.sha)
                continue
            assets = _assets(edited, cfg)
            rest = sorted(set(edited) - set(assets), key=lambda sp: (sp[1], sp[0]))
            entries.append(Entry(c.committed, c.sha, "conflict resolution while cherry-picking upstream %s"
                                 % every[c.sha], assets, rest, ungrouped=True))
            pick_entries = True
            continue
        domain = c.email.rpartition("@")[2].lower()
        if domain in cfg.upstream_author_domains and c.sha not in ours_listed:
            raise RecordError("%s is authored from %s but not listed in upstream.authored or "
                              "upstream.ours; classify it before generating" % (c.sha, domain))
        entries.append(entry)

    _check_dates(cfg, baselines, entries, merges)
    _check_tree_identical(git, cfg, baselines)
    has_merge_entries = any(e.sha in {c.sha for c in commits if len(c.parents) == 2} for e in entries)
    batches, single = _pick_batches(git, ref, commits, picked, authored, upstream_refs)
    upstream_entries = [e for e in upstream_entries if e.sha in authored or e.sha in single | kept]
    return Record(baselines, entries, merges, upstream_entries, redacted, has_merge_entries, batches, pick_entries)


def _pick_batches(git, ref, commits, picked, authored, upstream_refs):
    """(batches, picks left to list one by one). A batch is the clean picks one first-parent merge of
    ref brought in, or a run of clean picks committed directly on the first-parent line. A batch
    whose `<first>^..<last>` holds other clean picks or commits from outside ref's history since the
    baselines (upstream commits a merge brought in), or whose sources no single upstream ref holds,
    isn't described exactly by one line, so its picks are listed one by one."""
    by_sha = {c.sha: c for c in commits}
    clean = [c.sha for c in commits if c.sha in picked and c.sha not in authored]
    if not clean:
        return [], set()
    first_parents = []
    tip = git.run("rev-parse", ref + "^{commit}").strip()
    while tip in by_sha:
        first_parents.append(tip)
        tip = by_sha[tip].parents[0]
    clean_set = set(clean)

    def direct(sha):  # a clean pick committed on the first-parent line itself
        return sha in clean_set and len(by_sha[sha].parents) == 1

    landing, unit, newest = {}, {}, {}
    for f in reversed(first_parents):
        prev = by_sha[f].parents[0]
        unit[f] = unit[prev] if direct(f) and prev in unit and direct(prev) else f
        newest[unit[f]] = f
        stack = [f]
        while stack:
            sha = stack.pop()
            if sha in landing or sha not in by_sha:
                continue
            landing[sha] = f
            stack.extend(by_sha[sha].parents)
    groups = {}
    for sha in clean:
        groups.setdefault(unit[landing[sha]], []).append(sha)
    batches, single = [], set()
    for key, shas in groups.items():
        first, last = shas[0], shas[-1]
        source = _source_ref(git, [picked[s] for s in shas], upstream_refs)
        span = set(git.run("rev-list", first + "^.." + last).split())
        if source is None or span & clean_set != set(shas) or not span <= by_sha.keys():
            single.update(shas)
            continue
        batches.append(PickBatch(by_sha[newest[key]].committed, first, last, shas, source))
    return batches, single


def _source_ref(git, sources, upstream_refs):
    """The earliest-created upstream tag holding every source, named as upstream names it (the
    part after the glob's fixed prefix), or None. Branches and remote HEADs are never named: they
    move with every fetch."""
    # A ref holds every source iff it holds each independent one, usually just the newest.
    tips = git.run("merge-base", "--independent", *sources).split() if len(sources) > 1 else sources
    refs = None
    for tip in tips:
        holding = git.run("for-each-ref", "--format=%(refname)", "--sort=refname", "--sort=creatordate",
                          "--contains", tip, *upstream_refs).split()
        holding = [r for r in holding if not r.startswith(("refs/heads/", "refs/remotes/"))]
        refs = holding if refs is None else [r for r in refs if r in set(holding)]
    return _ref_label(refs[0], upstream_refs) if refs else None


def _ref_label(ref, globs):
    for g in globs:
        wild = min([g.index(ch) for ch in "*?[" if ch in g] or [len(g)])
        prefix = g[:wild].rpartition("/")[0] + "/"
        if wild < len(g) and ref.startswith(prefix):
            return ref[len(prefix):]
    return ref.rpartition("/")[2]


def rev_globs(globs):
    # git's --glob reads a pattern without a wildcard as "<pattern>/*", so pass exact refs as-is.
    return ["--glob=" + g if any(ch in g for ch in "*?[") else g for g in globs]


def pick_sources(git, ref, bases):
    """{commit: source} for the non-merge commits in bases..ref with a -x line (the last one)."""
    picks = {}
    for block in git.run("log", "--no-merges", "--format=%x1e%H%x1f%B", ref, "--not", *bases).split("\x1e")[1:]:
        sha, _, body = block.partition("\x1f")
        found = PICKED.findall(body)
        if found:
            picks[sha] = found[-1]
    return picks


def upstream_picks(git, ref, bases, upstream_refs, excludes=(), every=None, clean_paths=None):
    """(clean, missing): {pick: source} for the commits in bases..ref picked with -x from a commit
    reachable from upstream_refs whose `patch-id --verbatim` equals their source's, and the sources
    this repository doesn't have. A pick that was adapted, had conflicts resolved or came from our
    own branches, even a clean pick of our own clean pick, isn't clean. Excluded paths (git globs) are left out of both patches, so git never
    reads them. every, if given, gets {pick: source} for all picks of upstream commits; clean_paths
    {pick: paths} for each of those, the paths whose part of the diff has the patch-id of the
    source's part for the same path: upstream's, even when a conflict was resolved in another."""
    picks = pick_sources(git, ref, bases)
    sources = sorted(set(picks.values()))
    if not picks:
        return {}, []
    check = git.run("cat-file", "--batch-check", input="".join(s + "\n" for s in sources).encode())
    missing = [line.split()[0] for line in check.splitlines() if line.endswith(" missing")]
    present = [s for s in sources if s not in missing]
    # One walk: a source listed here is not reachable from any upstream ref.
    not_upstream = set(git.run("rev-list", *present, "--not", *rev_globs(upstream_refs)).split()) if present else set()
    upstream = {sha: src for sha, src in picks.items() if src in present and src not in not_upstream}
    if every is not None:
        every.update(upstream)
    ids = _path_patch_ids(git, list(upstream) + sorted(set(upstream.values())), excludes)
    clean = {sha: src for sha, src in upstream.items() if ids.get(sha) and ids.get(sha) == ids.get(src)}
    if clean_paths is not None:
        for sha, src in upstream.items():
            mine, theirs = ids.get(sha, {}), ids.get(src, {})
            clean_paths[sha] = {path for path, pid in mine.items() if theirs.get(path) == pid}
    return clean, missing


def _path_patch_ids(git, shas, excludes):
    """{commit: {path: [patch-id --verbatim of each part of the commit's -U0 diff for that path]}}
    from one git log and one git patch-id; a type change has two parts. A path is the one after the
    commit (a rename's new name). A source merge (cherry-pick -m 1) is compared by its diff against
    its first parent. -U0: a pick without its upstream predecessors has other context lines, and
    those must not change the id."""
    if not shas:
        return {}
    patches = git.call("log", "--no-walk=unsorted", "--stdin", "-p", "-U0", "--diff-merges=first-parent",
                       "--src-prefix=a/", "--dst-prefix=b/", "--format=commit %H", "--", ".",
                       *[":(exclude,glob)%s" % g for g in excludes], input="".join(s + "\n" for s in shas).encode())
    if patches.returncode != 0:
        raise GitError("git log -p: %s" % patches.stderr.decode(errors="replace").strip())
    out = patches.stdout
    # A line opening a commit or a path's part. Diff content lines carry a prefix, so never match.
    marks = [(0, b"commit")] if out.startswith(b"commit ") else []
    marks += [(m.start() + 1, m.group(1)) for m in DIFF_MARK.finditer(out)] + [(len(out), None)]
    keys, pieces, sha = [], [], None
    for (start, kind), (end, _) in zip(marks, marks[1:]):
        if kind == b"commit":
            sha = out[start + 7:out.index(b"\n", start)].decode()
            continue
        hunks = out.find(b"\n@@", start, end)
        renamed = RENAMED_TO.search(out, start, end if hunks < 0 else hunks)
        if renamed:
            path = _unquote(renamed.group(1))
        else:  # "diff --git a/<p> b/<p>", each name quoted the same way if it needs quoting
            names = out[start + 11:out.index(b"\n", start)]
            path = _unquote(names[:(len(names) - 1) // 2])[2:]
        # patch-id names each patch by the hex id on its "commit" line, so each part gets its index.
        pieces += [b"commit %040x\n\n" % len(keys), memoryview(out)[start:end]]
        keys.append((sha, path.decode(errors="replace")))
    # ponytail: holds git's output and one copy for patch-id; stream into patch-id if that gets too big.
    text = b"".join(pieces)
    del pieces, out, patches
    ids = {}
    for line in git.run("patch-id", "--verbatim", input=text).splitlines():
        pid, index = line.split()
        sha, path = keys[int(index, 16)]
        ids.setdefault(sha, {}).setdefault(path, []).append(pid)
    return ids


def _unquote(name):
    """A path as git's diff headers print it: C-quoted if it holds a quote, backslash or control
    character (non-ASCII stays raw with core.quotePath off)."""
    return codecs.escape_decode(name[1:-1])[0] if name.startswith(b'"') else name


def _resolve_baselines(git, cfg, ref):
    resolved = []
    for sha in cfg.baselines:
        try:
            full = git.run("rev-parse", "--verify", "-q", sha + "^{commit}").strip()
        except GitError:
            raise RecordError("baseline %s is not a commit in this repository" % sha)
        if not git.is_ancestor(full, ref):
            raise RecordError("baseline %s is not an ancestor of %s" % (full, ref))
        resolved.append((full, _date(git, full)))
    for a, _ in resolved:
        for b, _ in resolved:
            if a != b and git.is_ancestor(a, b):
                raise RecordError("baseline %s is an ancestor of baseline %s; list only the last merged "
                                  "upstream commits" % (a, b))
    return sorted(resolved)


def _commits(git, ref, baselines):
    # --date-order --reverse gives a stable, parents-first order. Author date (%ad) survives a
    # cherry-pick; the committer date does not.
    out = git.run("log", "--date-order", "--reverse", "--date=short", "--diff-merges=off",
                  "--name-status", "-M",
                  "--format=" + SEP.join(["%x1e%H", "%P", "%ad", "%cd", "%ae", "%an", "%cn", "%ce", "%s"]),
                  ref, "--not", *baselines)
    commits = []
    for block in out.split("\x1e")[1:]:
        head, _, body = block.partition("\n")
        sha, parents, date, committed, email, an, cn, ce, subject = head.split(SEP)
        commits.append(_Commit(sha, parents.split(), date, committed, email, [an, cn, email, ce], subject,
                               *_name_status(body)))
    return commits


def _upstream_parents(git, parents, ours):
    # A parent outside our history only brings upstream work in if the other parent does not
    # already contain it. Our first PR merges onto a main still sitting at the fork point have an
    # upstream first parent and merge nothing from upstream.
    outside = []
    for p in parents:
        if p in ours:
            continue
        if not any(git.is_ancestor(p, q) for q in parents if q != p):
            outside.append(p)
    return outside


HANDLE = re.compile(r"(?<![\w.@/])@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?![\w/@-]|\.\w)")


def _redactor(identities):
    # The record ships in packages, so no names, emails or handles (OQ-2). Subjects are free text
    # and sometimes name a reviewer by handle; anything matching an identity from this commit
    # range is replaced. This cannot catch a person who never authored or committed here.
    words = set()
    for ident in identities:
        ident = ident.strip()
        if not ident or "[bot]" in ident or ident.lower() in SERVICE_IDENTITIES:
            continue
        words.add(ident)
        if ident.endswith("@users.noreply.github.com"):
            words.add(ident.split("@")[0].split("+")[-1])
    words = sorted((w for w in words if len(w) >= 4), key=lambda w: (-len(w), w))
    pattern = re.compile(r"(?<![\w.-])(%s)(?![\w-])" % "|".join(map(re.escape, words)), re.IGNORECASE) if words else None
    # Any @handle goes too, ours or not; an npm scope (@types/node) or an email address is no handle.
    return lambda s: HANDLE.sub("[person]", pattern.sub("[person]", s) if pattern else s)


def _remerge_changes(git, sha):
    return _name_status(git.run("show", "--remerge-diff", "--format=", "--name-status", "-M", sha))


def _name_status(text):
    """([(status, path)], {new path: old path} for renames and copies)"""
    changes, renamed_from = [], {}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if any(p.startswith('"') for p in parts[1:]):
            # Still quoted with quotePath off: the name holds a tab, newline or quote.
            raise RecordError("cannot parse path %r" % parts[-1])
        status = parts[0][0]
        changes.append((status, parts[-1]))
        if status in "RC":
            renamed_from[parts[-1]] = parts[1]
    return changes, renamed_from


def _date(git, sha):
    return git.run("log", "-1", "--date=short", "--format=%ad", sha).strip()


def _only_record(changes, cfg):
    return bool(changes) and all(path == cfg.record_file for _, path in changes)


def _merge_subject(subject):
    # Merge subjects carry branch names ("from <owner>/<branch>"), which carry handles. The PR
    # number is the only part worth keeping.
    m = PR_NUMBER.match(subject)
    return ("changes made in the merge of pull request %s" % m.group(1)) if m else "changes made in the merge"


def _assets(changes, cfg):
    return sorted({(s, p) for s, p in changes if is_asset(p, cfg)}, key=lambda sp: (sp[1], sp[0]))


def _trees(git, c, cfg, assets, changed=()):
    if max(len(assets), len(changed)) <= cfg.asset_group_above:
        return None
    before = set()
    for p in c.parents:
        before.update(_ls_tree(git, p))
    return frozenset(before), frozenset(_ls_tree(git, c.sha))


def _ls_tree(git, sha):
    return git.run("ls-tree", "-r", "-z", "--name-only", sha).split("\0")[:-1]


def is_asset(path, cfg):
    base = path.rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatchcase(base, p.lower()) for p in cfg.asset_patterns)


def _check_tree_identical(git, cfg, baselines):
    # Several upstream commits can carry the release tree (the release-branch tip, its merges into
    # master and develop). The baseline is whichever one our history descends from; this line
    # makes the choice between them irrelevant to a reader, so it must be true.
    if not cfg.tree_identical:
        return
    label, sha = cfg.tree_identical
    if len(baselines) != 1:
        raise RecordError("upstream.treeIdenticalTo needs exactly one baseline")
    try:
        want = git.run("rev-parse", "--verify", "-q", sha + "^{tree}").strip()
    except GitError:
        raise RecordError("upstream.treeIdenticalTo %s (%s) is not in this repository" % (label, sha))
    if git.run("rev-parse", baselines[0][0] + "^{tree}").strip() != want:
        raise RecordError("baseline %s is not tree-identical to %s (%s)" % (baselines[0][0], label, sha))


def _check_dates(cfg, baselines, entries, merges):
    newest = max(d for _, d in baselines)
    early = [e for e in entries if e.date < newest]
    if early and not cfg.reapplied_date and not merges:
        raise RecordError("%d entries predate the baseline (%s) but the record has neither "
                          "record.reappliedDate nor an upstream merge to explain them; first: %s"
                          % (len(early), newest, early[0].sha))
