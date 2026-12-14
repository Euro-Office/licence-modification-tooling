"""Header gates for an upstream merge.

python3 -m modrecord.headers --repo DIR --pin SHA --base SHA [--base SHA ...] [--ref HEAD] [--phrase TEXT ...]
                             [--allow GLOB ...] [--exclude GLOB ...] [--stamp]

1. Retention (Term 1): every line of each upstream header at the pin survives in the ref.
   Lines we add alongside are allowed.
2. Removed clauses: no file in the ref carries a removed-clause phrase unless the pin carries
   it in that file too. Upstream-shipped hits are reported but don't fail; they go to a person.
   A file outside the pin listed as headers.keepHeader in --config keeps the header of the
   upstream commit named there instead, and must carry it unchanged.
3. Licence file: the ref's root licence files are exactly the pin's, byte for byte.
4. Notice: files our commits in base..ref changed beyond the header (an upstream -x pick isn't
   ours in a path whose diff has its source's patch-id) carry our block right after the upstream
   header, so do upstream files only a base has whose header lost lines; new files carry the SPDX
   pair. Files that can't hold a comment are exempt. --stamp writes what's missing into the
   working tree.
   --base none: a repository that shares no history with upstream. Every file is ours and carries
   the SPDX pair, except files copied from upstream: those that carry an upstream header, and those
   a REUSE.toml annotation gives the marker's copyright with precedence "aggregate" (modified
   upstream files with our notice in the file). They carry our block.

Everything compares the pin's tree with the ref's, never ancestry, so the pin may be an upstream
commit we cherry-picked from rather than merged.

Exit codes: 0 pass, 1 a gate failed, 2 error. Only paths are printed, never file contents, so
the tool can run over any tree; pass --exclude to skip paths it must not read.
"""
import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Dict, List

from .collect import DEFAULT_UPSTREAM_REFS, RecordError, upstream_picks
from .config import ConfigError, values as config_values
from .gitio import Git, GitError

DEFAULT_MARKER = "Ascensio System SIA"
# Both sentences wrap in the 9.3 header, so match their opening words only.
DEFAULT_PHRASES = ["Pursuant to Section 7(b)", "Pursuant to Section 7(e)"]
COPYRIGHT = "SPDX-FileCopyrightText: Euro-Office contributors"
# A year or range in front of the name is the same notice: "2026 Euro-Office contributors".
COPYRIGHT_RX = re.compile(r"SPDX-FileCopyrightText:\s*(?:\d{4}(?:\s*-\s*\d{4})?,?\s+)?Euro-Office contributors")
OUR_BLOCK = [COPYRIGHT,
             "Modified by Euro-Office contributors, see MODIFICATIONS.txt"]
NEW_BLOCK = ["SPDX-License-Identifier: AGPL-3.0-only", COPYRIGHT]
# Files that can hold a comment, by name, when they carry no upstream header to copy the style
# from. Everything else (JSON, locale data, images, binaries) is exempt; the record covers it.
STYLES = {ext: style for style, exts in (
    ("/*", "c cc cpp cxx h hh hpp m mm js jsx mjs cjs ts tsx css less scss java cs go rs swift kt php"),
    ("#", "py sh bash rb pl pm yml yaml toml cmake pri pro mk gyp gypi"),
    ("<!--", "html htm xml xsl xslt")) for ext in exts.split()}
NAMED_STYLES = {"Makefile": "#", "Dockerfile": "#", "CMakeLists.txt": "#"}
LICENCE_FILE = re.compile(r"^(licen[cs]e|copying)(\.[a-z]+)?$", re.IGNORECASE)
PREAMBLE = re.compile(r"^(﻿|#!|<\?php|<\?xml|<!DOCTYPE|#\s*-\*-|#\s*(vim?|coding)[:=]|#\s*(syntax|escape|check)\s*=)",
                      re.IGNORECASE)  # the last: Dockerfile parser directives
# '#' lines that are code: C and Inno Setup preprocessor (desktop-apps package/inno/defines.iss).
DIRECTIVE = re.compile(r"#\s*(define|undef|include|if|ifdef|ifndef|elif|else|endif|pragma|error|import)\b")


@dataclass
class Report:
    checked: int = 0
    not_preserved: List[str] = field(default_factory=list)
    absent: List[str] = field(default_factory=list)
    ours: Dict[str, List[str]] = field(default_factory=dict)      # phrase -> paths we carry
    upstream: Dict[str, List[str]] = field(default_factory=dict)  # phrase -> paths the pin carries too
    licence: List[str] = field(default_factory=list)              # problems
    changed: int = 0  # changed beyond the header since the pin, renames and copies included
    copied: int = 0   # renamed or copied out of an upstream file
    new: int = 0
    exempt: int = 0   # can't hold a comment, or a new file naming another licence
    upstream_only: int = 0  # differ from the pin, but only upstream commits changed them
    missing_block: List[str] = field(default_factory=list)
    missing_spdx: List[str] = field(default_factory=list)
    copy_header_lost: List[str] = field(default_factory=list)
    upstream_not_at_pin: List[str] = field(default_factory=list)  # for a person, doesn't fail
    unstampable: List[str] = field(default_factory=list)  # --base none: no comment style to write with
    derived_unmatched: List[str] = field(default_factory=list)    # --base none: REUSE.toml upstream globs naming no file
    kept_wrong: List[str] = field(default_factory=list)  # headers.keepHeader paths at the pin, gone, or with another header

    def failed(self, allow, stamped=False):
        """stamped: --stamp wrote the missing blocks, so only what it can't fix counts."""
        flagged = [p for paths in self.ours.values() for p in paths] + self.copy_header_lost + self.kept_wrong + \
            (self.unstampable if stamped else self.missing_block + self.missing_spdx)
        return bool(self.not_preserved or self.licence or self.derived_unmatched or [p for p in flagged if not _glob_match(p, allow)])


SCAN_LINES = 40


def header_lines(text, marker):
    """The first comment block within the first SCAN_LINES lines that names the marker.

    Usually that's the leading block, but some upstream files put it after a shebang, a
    DOCTYPE or even their imports (sdkjs common/bidi/generate-types.py).
    """
    lines = _lines(text)
    span = header_span(lines, marker)
    return None if span is None else [ln.rstrip() for ln in lines[span[0]:span[1]] if ln.strip()]


def _lines(text):
    lines = text.splitlines()
    if lines:
        lines[0] = lines[0].lstrip("\ufeff")
    return lines


def header_span(lines, marker):
    """(start, end) line indexes of the header block that names the marker, or None."""
    head = lines[:SCAN_LINES + 40]
    i = 0
    while i < min(len(head), SCAN_LINES):
        block, nxt = _comment_block(head, i)
        if block is None:
            i += 1
            continue
        if marker in "\n".join(ln for ln in block if not DIRECTIVE.match(ln.lstrip())):
            return i, nxt
        i = nxt
    return None


def _preamble_end(lines):
    i = 0
    while i < len(lines) and PREAMBLE.match(lines[i].lstrip()):
        i += 1
    return i


def _leading_end(lines):
    """Index of the first line after the preamble, blank lines and comment blocks at the top."""
    i = _preamble_end(lines)
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        block, nxt = _comment_block(lines, i)
        if block is None:
            return i
        i = nxt
    return i


def _notice_region(lines, marker):
    """Where our block must be: the upstream header plus the comment block right after it, or
    the comment blocks at the top when there is no upstream header."""
    span = header_span(lines, marker)
    if span is None:
        return lines[:_leading_end(lines)]
    j = span[1]
    while j < len(lines) and not lines[j].strip():
        j += 1
    block, nxt = _comment_block(lines, j) if j < len(lines) else (None, j)
    return lines[span[0]:nxt if block else span[1]]


def _masked(text, marker):
    """The content without the upstream header, our own block lines and the blank lines at the top,
    so header-only changes (restoring upstream's, adding ours) don't count. Every other line counts,
    #include, #define and /// directives among them."""
    lines = _lines(text)
    span = header_span(lines, marker)
    if span:
        lines = lines[:span[0]] + lines[span[1]:]
    end, i, kept = _leading_end(lines), 0, []
    while i < end:
        block, nxt = _comment_block(lines, i)
        if block is None:
            kept += [ln for ln in lines[i:nxt] if ln.strip()]
            i = nxt
            continue
        rest = [ln for ln in block if not _our_line(ln)]
        if len(rest) < len(block) and all(ln.strip() in ("/*", "*/", "<!--", "-->") for ln in rest):
            rest = []
        kept += rest
        i = nxt
    return kept + lines[end:]


def _our_line(line):
    return bool(COPYRIGHT_RX.search(line)) or any(t in line for t in (OUR_BLOCK[1], NEW_BLOCK[0]))


# A copyright line naming the marker, not just a comment that mentions it.
COPYRIGHT_LINE = re.compile(r"^[\s/*#;!<-]*(\(c\)\s*)?(Copyright|SPDX-FileCopyrightText:)", re.IGNORECASE)


def _own_notice(lines, marker):
    """What the top comments outside the upstream header say: "ours" if they carry our SPDX pair
    and there is no real upstream header (only a comment naming the marker), "other" if they name
    another licence (an org-template MIT workflow, a test under AGPL-3.0-or-later), else None."""
    span = header_span(lines, marker)
    real = bool(span) and any(marker in ln and COPYRIGHT_LINE.match(ln) for ln in lines[span[0]:span[1]])
    if span:
        lines = lines[:span[0]] + lines[span[1]:]
    top = lines[:_leading_end(lines)]
    if _has(top, NEW_BLOCK):
        return None if real else "ours"
    if any("SPDX-License-Identifier:" in ln and NEW_BLOCK[0] not in ln for ln in top):
        return "other"
    return None


def _has(lines, texts):
    return all(any(COPYRIGHT_RX.search(ln) if t == COPYRIGHT else t in ln for ln in lines) for t in texts)


def comment_style(path, text, marker):
    """The opener our block uses: the upstream header's own, else by file name. None: exempt."""
    if "\0" in text:
        return None
    lines = _lines(text)
    span = header_span(lines, marker)
    if span:
        first = lines[span[0]].lstrip()
        return next(o for o in ("/*", "<!--", "//", "#") if first.startswith(o))
    name = path.rsplit("/", 1)[-1]
    if name.endswith((".html.deploy", ".html.desktop")):  # web-apps entry page templates
        name = name.rsplit(".", 1)[0]
    style = NAMED_STYLES.get(name) or STYLES.get(name.rsplit(".", 1)[-1].lower() if "." in name else "")
    # an XML file behind a code extension, e.g. a Qt Linguist .ts file, takes XML comments
    return "<!--" if style and lines and lines[0].startswith("<?xml") else style


def _block(style, texts):
    if style == "/*":
        return ["/*"] + [" * " + t for t in texts] + [" */"]
    if style == "<!--":
        return ["<!--"] + ["  " + t for t in texts] + ["-->"]
    return ["%s %s" % (style, t) for t in texts]


def stamp_text(path, text, texts, marker):
    """text with the texts block added where the gate looks for it; unchanged if already there."""
    bom = "﻿" if text.startswith("﻿") else ""
    text = text[len(bom):]
    plain, lines = text.splitlines(), text.splitlines(True)
    style = comment_style(path, text, marker)
    span = header_span(plain, marker) if texts is OUR_BLOCK else None
    if style is None or _has(_notice_region(plain, marker) if span else plain[:_leading_end(plain)], texts):
        return bom + text
    if span:
        at, block = span[1], [""] + _block(style, texts)
    else:
        at, block = _preamble_end(plain), _block(style, texts) + [""]
    near = lines[at - 1] if at else lines[0] if lines else ""
    nl = "\r\n" if near.endswith("\r\n") else "\n"
    head = "".join(lines[:at])
    if head and not head.endswith(("\n", "\r")):
        head += nl
    return bom + head + "".join(ln + nl for ln in block) + "".join(lines[at:])


def stamp(repo, report, marker=DEFAULT_MARKER, allow=()):
    """Write the missing blocks into the working tree. Never touches an existing line."""
    stamped = []
    todo = [(p, OUR_BLOCK) for p in report.missing_block] + [(p, NEW_BLOCK) for p in report.missing_spdx]
    for p, texts in sorted(todo):
        if _glob_match(p, allow):
            continue
        full = os.path.join(repo, p)
        with open(full, encoding="utf-8", errors="surrogateescape", newline="") as f:
            text = f.read()
        if comment_style(p, text, marker) is None:
            report.unstampable.append(p)
            continue
        new = stamp_text(p, text, texts, marker)
        if new != text:
            with open(full, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
                f.write(new)
            stamped.append(p)
    return stamped


def _comment_block(lines, i):
    """(block, next index) if a comment block starts at line i, else (None, i + 1)."""
    first = lines[i].lstrip()
    if PREAMBLE.match(first):
        return None, i + 1
    for opener, closer in (("/*", "*/"), ("<!--", "-->")):
        if first.startswith(opener):
            j = i
            while j < len(lines) and closer not in lines[j]:
                j += 1
            return lines[i:j + 1], j + 1
    for prefix in ("//", "#"):
        if first.startswith(prefix):
            j = i
            while j < len(lines) and lines[j].lstrip().startswith(prefix):
                j += 1
            return lines[i:j], j
    return None, i + 1


class Blobs:
    """Streams blob contents through one `git cat-file --batch`."""

    def __init__(self, repo):
        self.proc = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def text(self, sha):
        self.proc.stdin.write((sha + "\n").encode())
        self.proc.stdin.flush()
        head = self.proc.stdout.readline().split()
        if len(head) < 3 or head[-1] == b"missing":  # "<rev>:<path with spaces> missing"
            raise GitError("blob %s missing" % sha)
        data = self.proc.stdout.read(int(head[2]))
        self.proc.stdout.read(1)
        return data.decode(errors="replace")

    def close(self):
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.proc.wait()


def _raw(git, a, b, excludes, *find):
    """(mode, old sha, new sha, status letter, path in a, path in b) per file; by default copies are
    found against all of a."""
    return _entries(git.run("diff", "--raw", "-z", "--no-abbrev", *(find or ("-M", "-C", "-C")), a, b, "--",
                            *_pathspec(excludes)).split("\0"))


def _entries(fields):
    """Parse `--raw -z` records: (mode, old sha, new sha, status letter, old path, new path)."""
    i = 0
    while i < len(fields) and fields[i].startswith(":"):
        _, mode, old_sha, new_sha, status = fields[i].split(" ")
        n = 3 if status[0] in "RC" else 2
        yield mode, old_sha, new_sha, status[0], fields[i + 1], fields[i + n - 1]
        i += n


def our_changes(git, blobs, ref, bases, marker, upstream_refs=DEFAULT_UPSTREAM_REFS, excludes=(), picked=None):
    """{path in ref: its name before our first rename} for each path a commit in bases..ref other
    than an upstream -x pick whose diff of that path is the source's changed beyond the header. picked,
    if given, gets {path: "source:path"} for the last pick of an upstream commit, clean or adapted, that
    wrote each path.

    One `git log --raw` parents first, carrying a state per commit along the graph: a commit starts
    from its parent's, a merge from the union of its parents' that it kept, following the renames
    and deletes it took from another side. So the result doesn't depend on the walk order.
    """
    every, clean_paths = {}, {}
    _, missing = upstream_picks(git, ref, bases, upstream_refs, excludes, every, clean_paths)
    if missing:  # often our own pick from a contributor branch we don't have; ours is the safe side
        print("headers: warning: cherry-picked sources missing, their picks count as ours (fetch upstream "
              "if they are upstream commits): %s" % ", ".join(missing), file=sys.stderr)
    # --parents rewrites parents past commits the pathspec hides, so every parent is walked or outside.
    log = git.run("log", "-z", "--reverse", "--topo-order", "--full-history", "--parents", "--diff-merges=remerge",
                  "--raw", "--no-abbrev", "-M", "--format=%x1e%H %P", ref, "--not", *bases, "--",
                  *_pathspec(excludes))
    commits = []
    for block in log.split("\x1e")[1:]:
        head, _, body = block.partition("\0")
        sha, *parents = head.split()
        commits.append((sha, parents, list(_entries(body.lstrip("\n").split("\0")))))
    left = {}
    for _, parents, _ in commits:
        for p in parents:
            left[p] = left.get(p, 0) + 1
    states = {}

    def take(p):  # a parent's state, handed over to its last child
        left[p] -= 1
        return states.pop(p, {}) if left[p] == 0 else dict(states.get(p, {}))

    for sha, parents, entries in commits:
        inherited = {p: take(p) for p in parents}
        ours = _merged(git, sha, inherited, excludes) if len(parents) > 1 else next(iter(inherited.values()), {})
        for mode, old, new, status, src, path in entries:
            if picked is not None and sha in every and status != "D":
                picked[path] = "%s:%s" % (every[sha], path)
            if status == "D":
                ours.pop(path, None)
            elif status == "R" and src in ours:
                ours[path] = ours.pop(src)
            elif path in clean_paths.get(sha, ()) or mode == "160000":  # a submodule gitlink names a commit
                continue
            # ponytail: a merge counts unmasked; the old blobs remerge-diff shows are temporary objects.
            elif status != "M" or len(parents) > 1 or _masked(blobs.text(old), marker) != _masked(blobs.text(new), marker):
                ours.setdefault(path, src)
        states[sha] = ours
    return states[commits[-1][0]] if commits else {}


def _merged(git, sha, inherited, excludes):
    """The union of the parents' states, less what merge sha deleted and with what it renamed.
    A path only some parents hold may be gone; those are looked up in the merge's tree, and a
    parent that held a gone one is diffed against the merge."""
    union = {}
    for state in inherited.values():
        for path, origin in state.items():
            union.setdefault(path, origin)
    unsure = sorted(set(union) - set.intersection(*(set(s) for s in inherited.values())))
    gone = _missing(git, sha, unsure)
    for path in gone:
        del union[path]
    for parent, state in inherited.items():
        if gone & set(state):
            for _, _, _, status, src, dst in _raw(git, parent, sha, excludes, "-M"):
                if status == "R" and src in gone and src in state:
                    union.setdefault(dst, state[src])
    return union


def _missing(git, sha, paths):
    if not paths:
        return set()
    out = git.run("cat-file", "--batch-check=%(objecttype)", "-Z",
                  input="".join("%s:%s\0" % (sha, p) for p in paths).encode())
    return {p for p, line in zip(paths, out.split("\0")) if line.endswith(" missing")}


def notices(git, blobs, pin, ref, marker, excludes, report, bases=(), upstream_refs=DEFAULT_UPSTREAM_REFS):
    """Our block on upstream files we changed, the SPDX pair on files new to the pin and all bases.

    With bases, a file counts as ours only if a commit in bases..ref other than a clean upstream
    pick changed it (our_changes); without, every file that differs from the pin does.
    Copy detection runs against the whole pin and base trees (-C -C), so code copied or split
    out of an upstream file counts as a modified upstream file, not as a new one.
    """
    upstream_blob = {}  # upstream's version of a path: the source of its last upstream pick, else a base's
    ours = our_changes(git, blobs, ref, bases, marker, upstream_refs, excludes, upstream_blob) if bases else None
    new_to_bases, at_base = None, {}
    for base in bases:
        entries = list(_raw(git, base, ref, excludes))
        added = {p for _, _, _, s, _, p in entries if s == "A"}
        new_to_bases = added if new_to_bases is None else new_to_bases & added
        for _, old_sha, _, s, _, p in entries:
            if s == "M":
                at_base.setdefault(p, []).append(old_sha)
    entries = list(_raw(git, pin, ref, excludes))
    deleted = {src: old_sha for _, old_sha, _, status, src, _ in entries if status == "D"}
    for mode, old_sha, new_sha, status, _, dst in entries:
        if status == "A" and ours and ours.get(dst, dst) in deleted:
            # We renamed a pin file, then rewrote it below git's similarity threshold.
            status, old_sha = "R", deleted[ours[dst]]
        if status not in "AMRC":
            continue
        mine = ours is None or dst in ours
        if not mine and status != "A":
            report.upstream_only += 1
            continue
        new = blobs.text(new_sha) if mode in ("100644", "100755") else "\0"  # symlinks, submodules
        style = comment_style(dst, new, marker)
        lines = _lines(new)
        upstream_headed = status == "A" and style is not None and header_span(lines, marker) is not None
        if upstream_headed:
            report.upstream_not_at_pin.append(dst)  # deleted upstream since, or not picked yet
            # Not at the pin, so retention doesn't see it: dropping lines of upstream's header is our change.
            # Upstream's version: the source of the last upstream pick, else the bases' blobs.
            picked = _text_or_none(blobs, upstream_blob[dst]) if dst in upstream_blob else None
            known = [picked] if picked is not None else [blobs.text(b) for b in at_base.get(dst, [])]
            mine = mine or (bool(known) and not any(_keeps_header(t, new, marker) for t in known))
        if not mine:
            report.upstream_only += 1
            continue
        if style is None:
            report.exempt += 1
            continue
        if upstream_headed and ours is None:
            continue  # no base to tell whether we changed it: listed for a person
        own = _own_notice(lines, marker) if status == "A" else None
        if own == "other":
            report.exempt += 1
            continue
        if own == "ours":  # our file, though a comment in it may name the marker
            report.new += 1
            continue
        if status == "A" and not upstream_headed and (new_to_bases is None or dst in new_to_bases):
            report.new += 1
            if not _has(lines[:_leading_end(lines)], NEW_BLOCK):
                report.missing_spdx.append(dst)
            continue
        if status == "M" and _masked(blobs.text(old_sha), marker) == _masked(new, marker):
            continue
        report.changed += 1
        if status in "RC":  # retention covers M
            report.copied += 1
            if not _keeps_header(blobs.text(old_sha), new, marker):
                report.copy_header_lost.append(dst)
        if not _has(_notice_region(lines, marker), OUR_BLOCK):
            report.missing_block.append(dst)


def own_notices(git, blobs, ref, marker, excludes, derived, report):
    """--base none: no upstream history to tell ours from upstream's, so every file is ours. Files
    matching a derived glob, or that carry an upstream header, were copied from upstream: our block,
    even where the stamp has no comment style. The rest: the SPDX pair, unless they can't hold a
    comment or name another licence."""
    matched, skip = set(), _glob_rx(excludes).fullmatch
    for line in git.run("ls-tree", "-r", "-z", ref).split("\0"):
        if not line:
            continue
        meta, p = line.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind != "blob" or skip(p):  # submodule gitlinks
            continue
        if mode not in ("100644", "100755"):  # symlinks: --stamp would write through them
            report.exempt += 1
            continue
        text = blobs.text(sha)
        lines = _lines(text)
        listed = [g for g in derived if _glob_match(p, [g])]
        matched.update(listed)
        own = None if listed else _own_notice(lines, marker)
        if not listed and (own == "other" or comment_style(p, text, marker) is None):
            report.exempt += 1
        elif listed or (own is None and header_span(lines, marker) is not None):
            report.changed += 1
            if not _has(_notice_region(lines, marker), OUR_BLOCK):
                report.missing_block.append(p)
        else:
            report.new += 1
            if own is None and not _has(lines[:_leading_end(lines)], NEW_BLOCK):
                report.missing_spdx.append(p)
    report.derived_unmatched = [g for g in derived if g not in matched]


def _text_or_none(blobs, obj):
    try:
        return blobs.text(obj)
    except GitError:  # the source has the path under another name
        return None


def _keeps_header(old, new, marker):
    got = header_lines(new, marker) or []
    return all(line in got for line in header_lines(old, marker) or [])


def tree(git, ref, excludes):
    skip = _glob_rx(excludes).fullmatch
    blobs = {}
    for line in git.run("ls-tree", "-r", "-z", ref).split("\0"):
        if not line:
            continue
        meta, p = line.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind == "blob" and not skip(p):
            blobs[p] = sha
    return blobs


def reuse_paths(git, ref, marker=DEFAULT_MARKER):
    """The [[annotations]] path globs of the ref's REUSE.toml, as git globs: files whose licence
    is declared there (vendored code, rewritten modules, files that can't hold a comment) are never
    stamped or gated. A catch-all glob would switch every gate off, so it is an error.
    Returns (globs, upstream globs): the second those of annotations that give the marker's
    copyright with precedence "aggregate", modified upstream files with our notice in the file."""
    proc = git.call("show", "%s:REUSE.toml" % ref)
    if proc.returncode != 0:
        return [], []
    import tomllib  # Python 3.11; only repositories with a REUSE.toml need it
    try:
        annotations = tomllib.loads(proc.stdout.decode()).get("annotations", [])
        paths, upstream = [], []
        for annotation in annotations:
            path = annotation["path"]
            path = [path] if isinstance(path, str) else list(path)
            paths += path
            held = annotation.get("SPDX-FileCopyrightText", [])
            held = [held] if isinstance(held, str) else held
            if annotation.get("precedence") == "aggregate" and any(marker in c for c in held):
                upstream += path
        if not all(isinstance(p, str) for p in paths):
            raise TypeError("path must be a string or a list of strings")
    except (tomllib.TOMLDecodeError, TypeError, KeyError, AttributeError) as e:
        raise GitError("REUSE.toml at %s: %s" % (ref, e))
    # REUSE's '**' crosses directories wherever it stands, git's only next to a slash: src/**.js -> src/**/*.js
    paths, upstream = ([re.sub(r"\*\*(?!/|$)", "**/*", p) for p in ps] for ps in (paths, upstream))
    for p in paths:
        if all(_glob_rx([p]).fullmatch(probe) for probe in ("a", "b/c.d", "e/f/g")):
            raise GitError("REUSE.toml at %s: %r matches every file; the gates would check nothing" % (ref, p))
    return paths, upstream


def check(repo, pin, ref="HEAD", phrases=None, marker=DEFAULT_MARKER, excludes=(), fork=(), upstream_refs=DEFAULT_UPSTREAM_REFS,
          own=False, kept=None):
    """own: no upstream history (--base none), see own_notices; fork must be empty.
    kept: {path: upstream rev} of files outside the pin that keep that rev's header (kept_headers)."""
    kept = kept or {}
    git = Git(repo)
    annotated, derived = reuse_paths(git, ref, marker)
    if not own:
        derived = []
    excludes = list(excludes) + [g for g in annotated if g not in derived]
    for base in fork:  # a wrong base would exempt whatever it reaches
        if not git.is_ancestor(base, ref):
            raise GitError("--base %s is not an ancestor of %s" % (base, ref))
        if not git.run("for-each-ref", "--count=1", "--contains", base, *upstream_refs).strip():
            raise GitError("--base %s is not reachable from an upstream ref (%s); fetch upstream's tags or "
                           "pass --upstream-refs" % (base, " ".join(upstream_refs)))
    phrases = phrases or DEFAULT_PHRASES
    report = Report()
    base, head = tree(git, pin, excludes), tree(git, ref, excludes)
    blobs = Blobs(repo)
    try:
        for p, sha in sorted(base.items()):
            if p not in head:
                continue
            want = header_lines(blobs.text(sha), marker)
            if want is None:
                continue
            report.checked += 1
            if head[p] == sha:
                continue
            got = header_lines(blobs.text(head[p]), marker) or []
            if not all(line in got for line in want):
                report.not_preserved.append(p)
        report.absent = sorted(p for p in base if p not in head and
                               header_lines(blobs.text(base[p]), marker) is not None)
        if own:
            own_notices(git, blobs, ref, marker, excludes, derived, report)
        else:
            notices(git, blobs, pin, ref, marker, excludes, report, fork, upstream_refs)
        for p, rev in sorted(kept.items()):
            if not git.run("for-each-ref", "--count=1", "--contains", rev, *upstream_refs).strip():
                raise GitError("keepHeader %s: %s is not reachable from an upstream ref (%s)"
                               % (p, rev, " ".join(upstream_refs)))
            if p in base or p not in head:
                report.kept_wrong.append(p)
                continue
            want = header_lines(blobs.text("%s:%s" % (rev, p)), marker)
            got = [ln for ln in header_lines(blobs.text(head[p]), marker) or []
                   if not (COPYRIGHT_RX.search(ln) or OUR_BLOCK[1] in ln)]
            if want is None or got != want:
                report.kept_wrong.append(p)
    finally:
        blobs.close()
    for phrase in phrases:
        hits_ref = set(_grep(git, ref, phrase, excludes))
        hits_pin = set(_grep(git, pin, phrase, excludes))
        report.ours[phrase] = sorted(hits_ref - hits_pin - set(kept))
        report.upstream[phrase] = sorted(hits_ref & hits_pin)
    want = {p: s for p, s in base.items() if "/" not in p and LICENCE_FILE.match(p)}
    got = {p: s for p, s in head.items() if "/" not in p and LICENCE_FILE.match(p)}
    for p in sorted(set(want) | set(got)):
        if p not in got:
            report.licence.append("missing %s" % p)
        elif p not in want:
            report.licence.append("extra %s (the pin has %s)" % (p, ", ".join(sorted(want)) or "none"))
        elif want[p] != got[p]:
            report.licence.append("%s differs from the pin's" % p)
    return report


def kept_headers(path):
    """{path: upstream rev} from the headers.keepHeader = "<path> <rev>" lines of a config file."""
    kept = {}
    for value in config_values(path).get("headers.keepheader", []):
        p, _, rev = value.strip().rpartition(" ")
        if not p or p in kept:
            raise ConfigError("%s: headers.keepHeader %r: expected '<path> <upstream rev>', once per path" % (path, value))
        kept[p] = rev
    return kept


def _grep(git, ref, phrase, excludes):
    proc = git.call("grep", "-l", "-F", "-e", phrase, ref, "--", *_pathspec(excludes))
    if proc.returncode not in (0, 1):
        raise GitError("git grep: %s" % proc.stderr.decode(errors="replace").strip())
    return [line.split(":", 1)[1] for line in proc.stdout.decode().splitlines() if ":" in line]


def _pathspec(excludes):
    # Excludes go into git's own pathspec so git never opens those files. Always the
    # (exclude,glob) magic: a plain ':!dir/*/x' prefix exclude silently matches nothing.
    return ["."] + [":(exclude,glob)%s" % g for g in excludes]


def _glob_rx(globs):
    """One regex for git's glob magic: '**/' is zero or more directories, other '**' crosses
    directories, '*' and '?' don't, '[...]' is a class ('[!...]' negated)."""
    def one(g):
        out, i = [], 0
        while i < len(g):
            if g.startswith("**/", i):
                out.append("(?:.*/)?"); i += 3
            elif g.startswith("**", i):
                out.append(".*"); i += 2
            elif g[i] == "*":
                out.append("[^/]*"); i += 1
            elif g[i] == "?":
                out.append("[^/]"); i += 1
            elif g[i] == "[" and "]" in g[i + 2:]:
                j = g.index("]", i + 2)
                body = g[i + 1:j]
                out.append("[%s%s]" % ("^" if body[0] == "!" else "", re.escape(body[1:] if body[0] == "!" else body)))
                i = j + 1
            else:
                out.append(re.escape(g[i])); i += 1
        return "".join(out)
    return re.compile("|".join("(?:%s)" % one(g) for g in globs) if globs else "(?!)")


def _glob_match(path, globs):
    return bool(_glob_rx(globs).fullmatch(path))


def _paths(label, paths, allow):
    for p in paths:
        print("  %s %s" % ("allowed" if _glob_match(p, allow) else label, p))


OLD_HEADER_HINT = ("carries the pre-9.4 upstream header. If an upstream pick brought back a file we removed, "
                   "git rm it again; otherwise take the header from the pin")


def annotations(r, allow, pin):
    """GitHub workflow commands, one per failing path (its first problem below), for --github."""
    def esc(text, prop=False):
        text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        return text.replace(":", "%3A").replace(",", "%2C") if prop else text
    found = [(p, "upstream header changed: keep every line of %s's header (Term 1)" % pin) for p in r.not_preserved]
    found += [(p, "%s (%r)" % (OLD_HEADER_HINT, phrase)) for phrase, paths in r.ours.items() for p in paths]
    found += [(p, "we changed this upstream file: add the Euro-Office block after the upstream header "
                  "(modrecord.headers --stamp writes it)") for p in r.missing_block]
    found += [(p, "new file: add SPDX-License-Identifier: AGPL-3.0-only and "
                  "SPDX-FileCopyrightText: Euro-Office contributors") for p in r.missing_spdx]
    found += [(p, "copied out of an upstream file: keep its upstream header") for p in r.copy_header_lost]
    found += [("REUSE.toml", "%s names no file: drop it, or fix the path" % g) for g in r.derived_unmatched]
    found += [(p, "listed in headers.keepHeader: must be outside the pin and carry the listed upstream "
                  "version's header unchanged") for p in r.kept_wrong]
    first = {}
    for p, m in found:
        first.setdefault(p, m)
    lines = ["::error file=%s::%s" % (esc(p, True), esc(m)) for p, m in first.items() if not _glob_match(p, allow)]
    return lines + ["::error::licence file: %s" % esc(m) for m in r.licence]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="modrecord.headers", description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pin", required=True, help="the upstream commit merged or cherry-picked; need not be an ancestor")
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--base", required=True, action="append",
                    help="upstream commit our history forked from; repeat it for several lineages. "
                         "Commits in base..ref decide what is ours. 'none': no shared history, every file is ours "
                         "but upstream-headed ones and REUSE.toml's aggregate upstream annotations")
    ap.add_argument("--upstream-refs", action="append", metavar="GLOB",
                    help="refs a -x pick source must be reachable from to count as upstream (default: %s)"
                         % " ".join(DEFAULT_UPSTREAM_REFS))
    ap.add_argument("--phrase", action="append", help="removed-clause phrase (default: Section 7(b)/(e))")
    ap.add_argument("--marker", default=DEFAULT_MARKER)
    ap.add_argument("--allow", action="append", default=[],
                    help="git glob of paths a person cleared: may carry a phrase, need no notice; repeat it")
    ap.add_argument("--exclude", action="append", default=[],
                    help="git glob never read; repeat it. For web-apps' rewritten mobile modules pass all three: "
                         "'apps/*/mobile/src/**' 'apps/common/mobile/lib/**' '**/editor.jsx' "
                         "(** crosses directories)")
    ap.add_argument("--config", help="record config (configs/<repo>.conf); its headers.keepHeader lines list "
                                     "files outside the pin that keep an older upstream header")
    ap.add_argument("--github", action="store_true",
                    help="also print a GitHub Actions error annotation for each failing path")
    ap.add_argument("--stamp", action="store_true",
                    help="write the missing notices into the working tree of --repo (ref must be HEAD)")
    args = ap.parse_args(argv)
    if args.stamp and args.ref != "HEAD":
        print("headers: --stamp writes the working tree, so it needs --ref HEAD", file=sys.stderr)
        return 2
    own = "none" in args.base
    if own and len(args.base) > 1:
        print("headers: --base none can't be combined with other bases", file=sys.stderr)
        return 2
    try:
        kept = kept_headers(args.config) if args.config else {}
        r = check(args.repo, args.pin, args.ref, args.phrase, args.marker, args.exclude, [] if own else args.base,
                  args.upstream_refs or DEFAULT_UPSTREAM_REFS, own, kept)
        stamped = stamp(args.repo, r, args.marker, args.allow) if args.stamp else None
    except (GitError, RecordError, ConfigError, OSError) as e:
        print("headers: %s" % e, file=sys.stderr)
        return 2
    except Exception as e:  # 1 means "gate failed"; a crash must not look like that
        print("headers: internal error: %r" % e, file=sys.stderr)
        return 2
    print("retention: %d upstream headers checked, %d not preserved, %d files absent"
          % (r.checked, len(r.not_preserved), len(r.absent)))
    for p in r.not_preserved:
        print("  NOT PRESERVED %s" % p)
    for phrase in r.ours:
        print("removed clause %r: %d ours, %d shipped by upstream too"
              % (phrase, len(r.ours[phrase]), len(r.upstream[phrase])))
        _paths("OURS", r.ours[phrase], args.allow)
        if [p for p in r.ours[phrase] if not _glob_match(p, args.allow)]:
            print("  hint: OURS %s" % OLD_HEADER_HINT)
        for p in r.upstream[phrase]:
            print("  upstream %s" % p)
    if kept:
        print("kept upstream headers: %d listed, %d wrong" % (len(kept), len(r.kept_wrong)))
        _paths("KEPT HEADER WRONG", r.kept_wrong, args.allow)
    print("licence file: %s" % ("ok" if not r.licence else "; ".join(r.licence)))
    print("notice: %d changed by us (%d renamed or copied), %d new, %d exempt, %d changed by upstream only; "
          "%d missing our block, %d new missing the SPDX pair, %d copies missing the upstream header"
          % (r.changed, r.copied, r.new, r.exempt, r.upstream_only, len(r.missing_block), len(r.missing_spdx),
             len(r.copy_header_lost)))
    _paths("NO BLOCK", r.missing_block, args.allow)
    _paths("NO SPDX", r.missing_spdx, args.allow)
    _paths("HEADER LOST", r.copy_header_lost, args.allow)
    for g in r.derived_unmatched:
        print("  REUSE.toml: %s names no file" % g)
    print("upstream files not at the pin: %d" % len(r.upstream_not_at_pin))
    for p in r.upstream_not_at_pin:
        print("  upstream %s" % p)
    if stamped is not None:
        print("stamped: %d files" % len(stamped))
        for p in stamped:
            print("  stamped %s" % p)
    for line in annotations(r, args.allow, args.pin) if args.github and stamped is None else []:
        print(line)
    return 1 if r.failed(args.allow, stamped is not None) else 0


if __name__ == "__main__":
    sys.exit(main())
