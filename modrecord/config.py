"""Record configuration, in git-config syntax so git itself is the parser and there is no dependency.

Every value that ends up in the output comes from here or from the tree, never from the clone
(remote URLs, local branch names) or the clock.
"""
import re
import subprocess
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHA = re.compile(r"^[0-9a-f]{40}$")


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    name: str
    upstream_url: str
    commit_url_base: str
    baselines: List[str]
    record_file: str = "MODIFICATIONS.txt"
    notice: List[str] = field(default_factory=list)
    reapplied_date: Optional[str] = None
    # History reachable from this commit is left out (server: the tip of the imported old upstream
    # lineage, first parent of the 9.3.1 re-import merge)
    history_before: Optional[str] = None
    upstream_authored: List[str] = field(default_factory=list)
    # Our own commits whose author has an upstream.authorDomain address (not picks)
    upstream_ours: List[str] = field(default_factory=list)
    upstream_authored_heading: str = "Commits authored upstream, applied on top of the baseline:"
    upstream_author_domains: List[str] = field(default_factory=list)
    asset_patterns: List[str] = field(default_factory=list)
    asset_group_above: int = 20
    # (label, sha): an upstream commit the baseline's tree must equal, e.g. the v9.4.0.131 build
    tree_identical: Optional[Tuple[str, str]] = None


def load(path):
    return from_values(values(path), path)


def values(path):
    """{lower-case key: [values]} of a config file."""
    proc = subprocess.run(["git", "config", "-f", path, "--list", "-z"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise ConfigError("%s: %s" % (path, proc.stderr.decode().strip()))
    got = {}
    for item in proc.stdout.decode().split("\0"):
        if item:
            key, _, value = item.partition("\n")
            got.setdefault(key, []).append(value)
    return got


def _label_sha(value, source):
    if value is None:
        return None
    label, _, sha = value.rpartition(" ")
    if not label or not SHA.match(sha):
        raise ConfigError("%s: upstream.treeIdenticalTo must be '<label> <full sha>'" % source)
    return label, sha


def from_values(values, source="config"):
    def one(key, required=True, default=None):
        got = values.get(key.lower(), [])
        if len(got) > 1:
            raise ConfigError("%s: %s set %d times, expected once" % (source, key, len(got)))
        if not got:
            if required:
                raise ConfigError("%s: %s is required" % (source, key))
            return default
        return got[0]

    def many(key):
        return values.get(key.lower(), [])

    cfg = Config(
        name=one("record.name"),
        upstream_url=one("upstream.url"),
        commit_url_base=one("record.commitUrlBase"),
        baselines=many("upstream.baseline"),
        record_file=one("record.file", False, "MODIFICATIONS.txt"),
        notice=many("record.notice"),
        reapplied_date=one("record.reappliedDate", False),
        history_before=one("record.historyBefore", False),
        upstream_authored=many("upstream.authored"),
        upstream_ours=many("upstream.ours"),
        upstream_authored_heading=one("upstream.authoredHeading", False,
                                      Config.upstream_authored_heading),
        upstream_author_domains=[d.lower() for d in many("upstream.authorDomain")],
        asset_patterns=many("asset.pattern"),
        asset_group_above=int(one("asset.groupAbove", False, "20")),
        tree_identical=_label_sha(one("upstream.treeIdenticalTo", False), source),
    )
    if not cfg.baselines:
        raise ConfigError("%s: at least one upstream.baseline is required" % source)
    for sha in cfg.baselines + cfg.upstream_authored + cfg.upstream_ours + ([cfg.history_before] if cfg.history_before else []):
        if not SHA.match(sha):
            raise ConfigError("%s: %r is not a full 40-character SHA" % (source, sha))
    both = set(cfg.upstream_authored) & set(cfg.upstream_ours)
    if both:
        raise ConfigError("%s: listed in both upstream.authored and upstream.ours: %s"
                          % (source, ", ".join(sorted(both))))
    if cfg.reapplied_date and not DATE.match(cfg.reapplied_date):
        raise ConfigError("%s: record.reappliedDate must be YYYY-MM-DD" % source)
    if not cfg.commit_url_base.startswith("https://"):
        raise ConfigError("%s: record.commitUrlBase must be an https URL" % source)
    return cfg
