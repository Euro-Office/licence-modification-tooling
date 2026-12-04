"""python3 -m modrecord --repo DIR --config FILE [--ref REF] [--note] [-o FILE | --check FILE] [--upstream-refs GLOB ...]"""
import argparse
import os
import sys

from . import config as config_mod
from .collect import DEFAULT_UPSTREAM_REFS, RecordError, collect
from .gitio import Git, GitError
from .render import render, render_note
from .upstream import verify_baselines


def main(argv=None):
    ap = argparse.ArgumentParser(prog="modrecord", description="Generate the modification record.")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--ref", default="HEAD")
    out = ap.add_mutually_exclusive_group()
    out.add_argument("-o", "--output")
    out.add_argument("--check", metavar="FILE", help="exit 1 if FILE differs from a fresh generation")
    ap.add_argument("--note", action="store_true",
                    help="the short note committed as MODIFICATIONS.txt instead of the full record, "
                         "which release builds generate")
    ap.add_argument("--upstream-refs", action="append", default=[], metavar="GLOB",
                    help="refs holding upstream history (e.g. refs/remotes/onlyoffice-upstream/*); "
                         "when given, the configured baselines must be exactly the last merged "
                         "upstream commits. Also where -x pick sources must come from to count as "
                         "upstream (default: %s)" % " ".join(DEFAULT_UPSTREAM_REFS))
    args = ap.parse_args(argv)

    try:
        cfg = config_mod.load(args.config)
        if args.note:
            text = render_note(cfg)
        else:
            git = Git(args.repo)
            if args.upstream_refs:
                verify_baselines(git, cfg, args.ref, args.upstream_refs)
            text = render(collect(git, cfg, args.ref, args.upstream_refs or DEFAULT_UPSTREAM_REFS), cfg)
    except (config_mod.ConfigError, RecordError, GitError) as e:
        print("modrecord: %s" % e, file=sys.stderr)
        return 2
    except Exception as e:  # 1 means "stale" to --check callers; a crash must not look like that
        print("modrecord: internal error: %r" % e, file=sys.stderr)
        return 2
    return _write(args, text)


def _write(args, text):
    path = args.check or args.output
    if path and os.path.islink(path):
        print("modrecord: %s is a symlink, refusing to use it" % path, file=sys.stderr)
        return 2
    if args.check:
        with open(args.check, encoding="utf-8") as f:
            current = f.read()
        if current != text:
            print("modrecord: %s is not the regenerated %s" % (args.check, "note" if args.note else "record"),
                  file=sys.stderr)
            return 1
        return 0
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
