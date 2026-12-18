import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from modrecord import config as config_mod
from modrecord.__main__ import main
from modrecord.collect import RecordError, collect
from modrecord.gitio import Git
from modrecord.render import render
from modrecord.upstream import verify_baselines

UPSTREAM = ("Ascensio Dev", "dev@onlyoffice.com")
ALICE = ("Alice Example", "alice@example.org")
BOB = ("Bob Builder", "12345+bobthebuilder@users.noreply.github.com")


class Repo:
    """A throwaway repo with an upstream line and our line, built with real git."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="modrecord-")
        self.day = 0
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "https://github.com/example/core.git")

    def git(self, *args, who=ALICE, day=None):
        self.day += 1
        date = "2026-01-%02dT12:00:00+00:00" % (day or min(self.day, 28))
        env = dict(os.environ, GIT_AUTHOR_NAME=who[0], GIT_AUTHOR_EMAIL=who[1], GIT_AUTHOR_DATE=date,
                   GIT_COMMITTER_NAME=who[0], GIT_COMMITTER_EMAIL=who[1], GIT_COMMITTER_DATE=date,
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        return subprocess.run(["git", "-C", self.dir, *args], env=env, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()

    def commit(self, path, text, msg, who=ALICE, day=None):
        full = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)
        self.git("add", path, who=who)
        self.git("commit", "-q", "-m", msg, who=who, day=day)
        return self.git("rev-parse", "HEAD")

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def cfg(baselines, **extra):
    values = {
        "record.name": ["core"],
        "upstream.url": ["https://github.com/ONLYOFFICE/core"],
        "record.commiturlbase": ["https://github.com/Euro-Office/core/commit/"],
        "upstream.baseline": baselines,
        "upstream.authordomain": ["onlyoffice.com"],
        "asset.pattern": ["*.png", "*.svg"],
        "asset.groupabove": ["3"],
    }
    values.update({k.lower(): v for k, v in extra.items()})
    return config_mod.from_values(values)


def build_fork(r):
    """upstream: u1-u2 (fork point) -> u3 -> u4 ; ours: branch off u2, PR merge, then merge u4."""
    r.commit("a.txt", "one\ntwo\nthree\n", "upstream one", UPSTREAM)
    fork = r.commit("b.txt", "b\n", "upstream two", UPSTREAM)
    r.git("branch", "upstream")
    r.git("switch", "-q", "-c", "feature")
    r.commit("a.txt", "one\nTWO\nthree\n", "feat: our change", ALICE)
    r.git("switch", "-q", "main")
    r.git("merge", "-q", "--no-ff", "-m", "Merge pull request #3 from alice-handle/feature", "feature")
    r.git("switch", "-q", "upstream")
    r.commit("c.txt", "c\n", "upstream three", UPSTREAM)
    u4 = r.commit("d.txt", "d\n", "upstream four", UPSTREAM)
    r.git("switch", "-q", "main")
    r.git("merge", "-q", "--no-ff", "-m", "Merge branch 'upstream' of github.com:bobthebuilder/x", "upstream")
    return fork, u4


class GeneratorTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.fork, self.u4 = build_fork(self.r)

    def tearDown(self):
        self.r.cleanup()

    def gen(self, c, ref="HEAD"):
        git = Git(self.r.dir)
        return render(collect(git, c, ref), c)

    def test_one_link_pattern_in_header_not_per_entry(self):
        out = self.gen(cfg([self.u4]))
        self.assertIn("Commit details: https://github.com/Euro-Office/core/commit/<hash>", out)
        self.assertIn("Format: v4.", out)
        self.assertEqual(1, out.count("/commit/"))

    def test_opens_with_the_onlyoffice_notice_and_licence_pointer(self):
        out = self.gen(cfg([self.u4])).splitlines()
        self.assertEqual("This program is based on the original ONLYOFFICE software developed by "
                         "Ascensio System SIA.", out[0])
        self.assertIn("LICENSE", out[1])

    def test_idempotent(self):
        c = cfg([self.u4])
        self.assertEqual(self.gen(c), self.gen(c))

    def test_record_commit_does_not_list_itself(self):
        c = cfg([self.u4])
        first = self.gen(c)
        self.r.commit("MODIFICATIONS.txt", first, "chore: regenerate modifications")
        self.assertEqual(first, self.gen(c))

    def test_upstream_merge_classified_by_ancestry_not_subject(self):
        out = self.gen(cfg([self.u4]))
        block = out.split("Upstream merges:\n")[1].split("\n\n")[0].splitlines()
        self.assertEqual(1, len(block))
        self.assertIn("merged upstream %s" % self.u4, block[0])
        # The PR merge onto a main still at the fork point merges nothing from upstream.
        self.assertNotIn(self.fork, block[0])

    def test_last_merged_upstream_is_the_only_valid_baseline(self):
        verify_baselines(Git(self.r.dir), cfg([self.u4]), "HEAD", ["refs/heads/upstream"])
        with self.assertRaises(RecordError):
            verify_baselines(Git(self.r.dir), cfg([self.fork]), "HEAD", ["refs/heads/upstream"])

    def test_merge_made_change_gets_its_own_entry(self):
        # Like core 196f0abed1: the merge drops a line neither side dropped.
        self.r.git("switch", "-q", "-c", "side", "HEAD~1")
        self.r.commit("e.txt", "e\n", "feat: side work")
        self.r.git("switch", "-q", "main")
        self.r.git("merge", "-q", "--no-ff", "--no-commit", "side")
        with open(os.path.join(self.r.dir, "a.txt"), "w") as f:
            f.write("one\nTWO\n")
        self.r.git("add", "a.txt")
        self.r.git("commit", "-q", "-m", "Merge pull request #9 from bobthebuilder/side")
        merge = self.r.git("rev-parse", "HEAD")
        out = self.gen(cfg([self.u4]))
        entry = out.split(merge + "  ", 1)[1].split("\n2026-", 1)[0]
        self.assertTrue(entry.startswith("changes made in the merge of pull request #9"))
        self.assertIn("Merge entries carry a fixed description", out)
        self.assertIn("changed M a.txt", entry)

    def test_no_personal_data_or_clone_urls(self):
        self.r.commit("e.txt", "e\n", "docs: typo", BOB)
        self.r.commit("f.txt", "f\n", "fix: address bobthebuilder review comments", ALICE)
        out = self.gen(cfg([self.u4]))
        self.assertNotRegex(out, r"[\w.+-]+@[\w-]+\.[\w.]+")
        for word in ("Alice Example", "Bob Builder", "bobthebuilder", "alice-handle", "example/core"):
            self.assertNotIn(word.lower(), out.lower())
        self.assertIn("fix: address [person] review comments", out)
        self.assertIn("[person] marks a removed name or handle", out)
        self.assertNotIn("[person] marks", self.gen(cfg([self.u4]), "HEAD~2"))

    def test_every_handle_is_redacted(self):
        self.r.commit("e.txt", "e\n", "Apply suggestion from @someone-else.", ALICE)
        self.r.commit("f.txt", "f\n", "chore(deps): bump @types/node, mail docs@example.org", ALICE)
        out = self.gen(cfg([self.u4]))
        self.assertIn("Apply suggestion from [person].", out)
        self.assertNotIn("someone-else", out)
        self.assertIn("bump @types/node, mail docs@example.org", out)

    def test_history_before_the_reimport_is_left_out(self):
        # server: an old copy of upstream with our commits on it, then upstream 9.3.1 re-imported.
        r = Repo()
        self.addCleanup(r.cleanup)
        old = r.commit("a.txt", "a\n", "old upstream commit", UPSTREAM, day=1)
        r.git("tag", "upstream/old", old)
        cut = r.commit("b.txt", "b\n", "feat: ours before the re-import", ALICE, day=2)
        r.git("switch", "-q", "--orphan", "upstream")
        base = r.commit("c.txt", "c\n", "upstream 9.3.1", UPSTREAM, day=3)
        r.git("switch", "-q", "main")
        r.git("merge", "-q", "--allow-unrelated-histories", "--no-ff", "-m", "merge upstream", "upstream")
        r.commit("d.txt", "d\n", "feat: ours after the re-import", ALICE, day=5)
        with self.assertRaises(RecordError):  # the old upstream commit is unclassified
            collect(Git(r.dir), cfg([base]), "HEAD")
        c = cfg([base], **{"record.historyBefore": [cut]})
        out = render(collect(Git(r.dir), c, "HEAD"), c)
        self.assertIn("History before %s is in this repository's git history" % cut, out)
        self.assertIn("ours after the re-import", out)
        self.assertNotIn("ours before the re-import", out)
        self.assertNotIn(cut + " (", out)  # the cut is no upstream parent of the merge
        refs = ["refs/heads/upstream", "refs/tags/upstream/*"]
        with self.assertRaises(RecordError):  # the old lineage looks like a second baseline
            verify_baselines(Git(r.dir), cfg([base]), "HEAD", refs)
        verify_baselines(Git(r.dir), c, "HEAD", refs)

    def test_upstream_authored_commit_must_be_classified(self):
        self.r.commit("g.txt", "g\n", "hotfix copied from 9.3.x", UPSTREAM)
        copy = self.r.git("rev-parse", "HEAD")
        with self.assertRaises(RecordError):
            self.gen(cfg([self.u4]))
        out = self.gen(cfg([self.u4], **{"upstream.authored": [copy]}))
        main_list, block = out.split("Commits authored upstream", 1)
        self.assertNotIn(copy, main_list)
        self.assertIn(copy, block)

    def test_upstream_ours_records_our_commit_by_an_upstream_domain_author(self):
        merge = self.r.git("rev-parse", "HEAD")  # the upstream merge
        fix = self.r.commit("g.txt", "g\n", "fix(docker): our own script", UPSTREAM)
        with self.assertRaises(RecordError):  # unlisted, it still stops the run
            self.gen(cfg([self.u4]))
        out = self.gen(cfg([self.u4], **{"upstream.ours": [fix]}))
        self.assertIn(fix, out)
        self.assertNotIn("Commits authored upstream", out)
        with self.assertRaises(RecordError):  # a listed SHA that matches nothing stops the run
            self.gen(cfg([self.u4], **{"upstream.ours": [fix, "1" * 40]}))
        with self.assertRaises(RecordError):  # so does a merge
            self.gen(cfg([self.u4], **{"upstream.ours": [fix, merge]}))
        with self.assertRaises(config_mod.ConfigError):
            cfg([self.u4], **{"upstream.ours": [fix], "upstream.authored": [fix]})

    def test_upstream_authored_names_the_pick_source_and_survives_a_rebase(self):
        self.r.git("switch", "-q", "upstream")
        u5 = self.r.commit("h.txt", "h\n", "upstream five", UPSTREAM)
        self.r.git("switch", "-q", "main")
        self.r.git("cherry-pick", "-x", u5)
        self.r.commit("h.txt", "h adapted\n", "unused")  # an adapted pick isn't clean: the list decides
        self.r.git("reset", "-q", "--soft", "HEAD~2")
        self.r.git("commit", "-q", "-C", "ORIG_HEAD~1")
        self.r.git("tag", "upstream/v5", u5)
        out = self.gen(cfg([self.u4], **{"upstream.authored": [u5]}))
        pick = self.r.git("rev-parse", "HEAD")
        self.assertIn(pick, out.split("Commits authored upstream", 1)[1])
        self.r.git("commit", "-q", "--amend", "--no-edit", "--date=2026-01-02T00:00:00")  # a rebase rewrites it
        rebased = self.r.git("rev-parse", "HEAD")
        self.assertNotEqual(pick, rebased)
        self.assertIn(rebased, self.gen(cfg([self.u4], **{"upstream.authored": [u5]})).split("Commits authored upstream", 1)[1])
        with self.assertRaises(RecordError):  # a listed SHA that matches nothing still stops the run
            self.gen(cfg([self.u4], **{"upstream.authored": [u5, "1" * 40]}))

    def test_clean_pick_is_upstream_by_patch_id(self):
        self.r.git("switch", "-q", "upstream")
        u5 = self.r.commit("h.txt", "h\n", "upstream five", UPSTREAM)
        self.r.git("switch", "-q", "main")
        self.r.git("cherry-pick", "-x", u5)
        pick = self.r.git("rev-parse", "HEAD")
        with self.assertRaises(RecordError):  # u5 isn't reachable from an upstream ref yet
            self.gen(cfg([self.u4]))
        self.r.git("tag", "upstream/v5", u5)
        main_list, block = self.gen(cfg([self.u4])).split("Commits authored upstream", 1)
        self.assertNotIn(pick, main_list)
        self.assertIn(pick, block)

    def upstream_commit(self, files, msg):
        for p, text in files.items():
            with open(os.path.join(self.r.dir, p), "w") as f:
                f.write(text)
            self.r.git("add", p)
        self.r.git("commit", "-q", "-m", msg, who=UPSTREAM, day=5)
        return self.r.git("rev-parse", "HEAD")

    def test_pick_with_a_conflict_lists_only_the_conflicted_path(self):
        self.r.git("switch", "-q", "upstream")
        u5 = self.upstream_commit({"a.txt": "one\n2\nthree\n", "e.txt": "e\n"}, "upstream five")
        u6 = self.upstream_commit({"f.txt": "f\n", "g.txt": "g\n"}, "upstream six")
        self.r.git("tag", "upstream/v5")
        self.r.git("switch", "-q", "main")
        with contextlib.suppress(subprocess.CalledProcessError):  # a.txt: we changed line two too
            self.r.git("cherry-pick", "-x", u5)
        with open(os.path.join(self.r.dir, "a.txt"), "w") as f:
            f.write("one\n2 and TWO\nthree\n")
        self.r.git("add", "a.txt")
        self.r.git("-c", "core.editor=true", "cherry-pick", "--continue")
        conflicted = self.r.git("rev-parse", "HEAD")
        self.r.git("cherry-pick", "-n", u6)
        self.r.git("rm", "-q", "-f", "g.txt")  # left out; f.txt as upstream wrote it
        self.r.git("commit", "-q", "-m", "upstream six\n\n(cherry picked from commit %s)" % u6, who=UPSTREAM)
        partial = self.r.git("rev-parse", "HEAD")
        out = self.gen(cfg([self.u4]))  # both authored from onlyoffice.com, neither listed as authored
        main_list, block = out.split("Commits authored upstream", 1)
        self.assertEqual("conflict resolution while cherry-picking upstream %s\n%schanged M a.txt\n"
                         % (u5, " " * 12), self.entry(out, conflicted).split("\n\n")[0] + "\n")
        committed, authored = self.r.git("log", "-1", "--date=short", "--format=%cd %ad", conflicted).split()
        self.assertNotEqual(committed, authored)
        self.assertIn("%s  %s  conflict" % (committed, conflicted), out)  # when the edits were made
        self.assertIn("dated when the pick was committed", out)
        self.assertNotIn(partial, main_list)
        self.assertIn(partial + "  upstream six", block)

    def test_pick_conflict_entry_is_never_grouped(self):
        names = ["dir/%d.txt" % i for i in range(5)]
        os.makedirs(os.path.join(self.r.dir, "dir"))
        self.r.git("switch", "-q", "upstream")
        u5 = self.upstream_commit({p: "u\n" for p in names}, "upstream five")
        self.r.git("tag", "upstream/v5")
        self.r.git("switch", "-q", "main")
        self.r.git("cherry-pick", "-n", u5)
        for p in names[1:]:  # four of five edited: a group would claim dir/0.txt too
            with open(os.path.join(self.r.dir, p), "a") as f:
                f.write("ours\n")
        self.r.git("add", "dir")
        self.r.git("commit", "-q", "-m", "upstream five\n\n(cherry picked from commit %s)" % u5, who=UPSTREAM)
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["changed A %s" % p for p in names[1:]],
                         [l.strip() for l in self.entry(out, self.r.git("rev-parse", "HEAD")).split("\n\n")[0].splitlines()[1:]])

    def test_entries_before_baseline_need_an_explanation(self):
        # Our change predates u4, which is fine because an upstream merge explains it.
        self.assertIn("later merged or rebased onto it", self.gen(cfg([self.u4])))
        # A replayed commit keeps its old author date and no merge explains it.
        r = Repo()
        try:
            base = r.commit("a.txt", "a\n", "upstream", UPSTREAM, day=20)
            r.commit("a.txt", "b\n", "ours, replayed", ALICE, day=2)
            with self.assertRaises(RecordError):
                collect(Git(r.dir), cfg([base]), "HEAD")
            c = cfg([base], **{"record.reappliedDate": ["2026-10-01"]})
            self.assertIn("re-applied onto this baseline on 2026-10-01", render(collect(Git(r.dir), c, "HEAD"), c))
        finally:
            r.cleanup()

    def test_tree_identical_line_is_checked(self):
        # A merge of the release into master has the same tree as the release commit itself.
        self.r.git("switch", "-q", "upstream")
        release = self.r.git("rev-parse", "HEAD")
        self.r.git("switch", "-q", "-c", "umaster", "HEAD~1")
        self.r.git("merge", "-q", "--no-ff", "-m", "Merge branch release into master", "upstream")
        merged = self.r.git("rev-parse", "HEAD")
        self.r.git("switch", "-q", "main")
        self.r.git("merge", "-q", "--no-ff", "-m", "merge upstream master", "umaster")
        ok = cfg([merged], **{"upstream.treeIdenticalTo": ["v9.4.0.131 " + release]})
        self.assertIn("identical to ONLYOFFICE v9.4.0.131 (%s)" % release, self.gen(ok))
        bad = cfg([merged], **{"upstream.treeIdenticalTo": ["v9.4.0.131 " + self.fork]})
        with self.assertRaises(RecordError):
            self.gen(bad)

    def test_asset_paths_listed_and_grouped(self):
        for i in range(5):
            self.r.commit("img/icons/i%d.png" % i, "x%d" % i, "icon %d" % i)
        self.r.git("rm", "-q", "-r", "img")
        self.r.git("commit", "-q", "-m", "chore: drop icons")
        out = self.gen(cfg([self.u4]))
        for i in range(5):
            self.assertIn("asset A img/icons/i%d.png" % i, out)
        self.assertIn("asset D all 5 files under img/icons/ (png)", out)

    def add_assets(self, paths, msg):
        for p in paths:
            full = os.path.join(self.r.dir, p)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(p + msg)
        self.r.git("add", "-A")
        self.r.git("commit", "-q", "-m", msg)
        return self.r.git("rev-parse", "HEAD")

    def entry(self, out, sha):
        return out.split(sha + "  ", 1)[1].split("\n2026-", 1)[0]

    def test_added_and_modified_assets_grouped_above_the_limit(self):
        three = self.add_assets(["few/a.png", "few/b.png", "few/c.svg"], "feat: three icons")
        icons = ["img/%d.png" % i for i in range(6)]
        added = self.add_assets(icons + ["img/notes.txt"], "feat: icons")
        modified = self.add_assets(icons[:4], "perf: recompress")
        out = self.gen(cfg([self.u4]))
        # At the limit each path is named.
        self.assertEqual(["asset A few/a.png", "asset A few/b.png", "asset A few/c.svg"],
                         [line.strip() for line in self.entry(out, three).splitlines()[1:]])
        # Above it the group says it is every asset file there (notes.txt isn't one).
        self.assertEqual(["asset A all 6 files under img/ (png)"],
                         [line.strip() for line in self.entry(out, added).splitlines()[1:]])
        self.assertEqual(["asset M 4 of 6 files under img/ (png)"],
                         [line.strip() for line in self.entry(out, modified).splitlines()[1:]])
        self.assertIn("git show --name-status [--remerge-diff] <hash> -- <dir>", out)

    def test_group_of_one_names_its_path(self):
        sha = self.add_assets(["a/1.png", "a/2.png", "a/3.png", "b/x.svg"], "feat: art")
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["asset A all 3 files under a/ (png)", "asset A b/x.svg"],
                         [line.strip() for line in self.entry(out, sha).splitlines()[1:]])

    def pick(self, source, adapt=False, day=None):
        self.r.git("cherry-pick", "-x", source, day=day)
        if adapt:
            path = self.r.git("show", "--format=", "--name-only", "HEAD")
            with open(os.path.join(self.r.dir, path), "a") as f:
                f.write("adapted\n")
            self.r.git("commit", "-q", "-a", "--amend", "--no-edit", "--reset-author", day=day)
        return self.r.git("rev-parse", "HEAD")

    def upstream_commits(self, n):
        self.r.git("switch", "-q", "upstream")
        shas = [self.r.commit("up%d.txt" % i, "u%d\n" % i, "upstream fix %d" % i, UPSTREAM) for i in range(n)]
        self.r.git("tag", "upstream/v5")
        self.r.git("switch", "-q", "main")
        return shas

    def test_clean_picks_one_line_per_merged_batch(self):
        src = self.upstream_commits(4)
        self.r.git("switch", "-q", "-c", "backport")
        picks = [self.pick(s, adapt=(i == 2)) for i, s in enumerate(src)]
        self.r.git("switch", "-q", "main")
        self.r.git("merge", "-q", "--no-ff", "-m", "Merge pull request #7 from x/backport", "backport")
        landed = self.r.git("log", "-1", "--date=short", "--format=%cd")
        out = self.gen(cfg([self.u4]))
        main_list, block = out.split("Commits authored upstream", 1)
        # The adapted pick in the middle is ours and keeps its entry; the range still holds it.
        self.assertIn(picks[2], main_list)
        for p in picks[:2] + picks[3:]:
            self.assertNotIn(p, main_list)
        self.assertEqual(["%s  3 clean picks in %s^..%s from https://github.com/ONLYOFFICE/core v5"
                          % (landed, picks[0], picks[3])], [l for l in block.splitlines() if "clean picks in" in l])
        self.assertNotEqual(landed, self.r.git("log", "-1", "--date=short", "--format=%ad", picks[0]))
        self.assertIn("which carry the landing date", out)
        self.assertEqual(out, self.gen(cfg([self.u4])))
        # A later upstream tag holding the same sources doesn't change the line.
        self.r.git("switch", "-q", "upstream")
        self.r.commit("later.txt", "later\n", "upstream later", UPSTREAM)
        self.r.git("tag", "upstream/v6")
        self.r.git("switch", "-q", "main")
        self.assertEqual(out, self.gen(cfg([self.u4])))

    def batch_lines(self, out):
        return [l for l in out.splitlines() if re.match(r"\d{4}-\d\d-\d\d  \d+ clean picks? in ", l)]

    def test_direct_pick_runs_split_at_an_adapted_pick(self):
        src = self.upstream_commits(5)
        # A run is dated by the commit date of its newest pick.
        picks = [self.pick(s, adapt=(i == 2), day=10 + i) for i, s in enumerate(src)]
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["2026-01-11  2 clean picks in %s^..%s from https://github.com/ONLYOFFICE/core v5"
                          % (picks[0], picks[1]),
                          "2026-01-14  2 clean picks in %s^..%s from https://github.com/ONLYOFFICE/core v5"
                          % (picks[3], picks[4])], self.batch_lines(out))
        self.assertIn(picks[2], out.split("Commits authored upstream", 1)[0])

    def test_batch_whose_range_holds_other_clean_picks_is_listed_per_commit(self):
        src = self.upstream_commits(3)
        self.r.git("switch", "-q", "-c", "first")
        early = self.pick(src[0])
        self.r.git("switch", "-q", "-c", "second", "main")
        middle = self.pick(src[1])
        self.r.git("merge", "-q", "--no-ff", "-m", "merge first", "first")
        late = self.pick(src[2])
        self.r.git("switch", "-q", "main")
        self.r.git("merge", "-q", "--no-ff", "-m", "Merge pull request #1 from x/first", "first")
        self.r.git("merge", "-q", "--no-ff", "-m", "Merge pull request #2 from x/second", "second")
        out = self.gen(cfg([self.u4]))
        # middle^..late also holds early, which the first merge landed.
        lines = self.batch_lines(out)
        self.assertEqual(1, len(lines))
        self.assertIn("1 clean pick in %s^..%s" % (early, early), lines[0])
        block = out.split("Commits authored upstream", 1)[1]
        self.assertIn("  %s  upstream fix 1" % middle, block)
        self.assertIn("  %s  upstream fix 2" % late, block)

    def test_batch_whose_range_holds_upstream_commits_is_listed_per_commit(self):
        self.r.git("switch", "-q", "-c", "updev", "upstream")
        src = [self.r.commit("up%d.txt" % i, "u%d\n" % i, "upstream fix %d" % i, UPSTREAM) for i in range(3)]
        self.r.git("tag", "upstream/v5")
        self.r.git("switch", "-q", "upstream")
        v6 = self.r.commit("v6.txt", "v6\n", "upstream v6 work", UPSTREAM)
        self.r.git("switch", "-q", "-c", "backport", "main")
        first = self.pick(src[0])
        self.r.git("switch", "-q", "main")
        self.r.git("merge", "-q", "--no-ff", "-m", "Merge upstream v6", "upstream")
        self.r.git("switch", "-q", "backport")
        self.r.git("merge", "-q", "--no-ff", "-m", "merge main", "main")
        rest = [self.pick(src[1]), self.pick(src[2])]
        self.r.git("switch", "-q", "main")
        self.r.git("merge", "-q", "--no-ff", "-m", "Merge pull request #9 from x/backport", "backport")
        out = self.gen(cfg([v6]))
        # first^..rest[-1] also holds the upstream v6 commit the merge of main brought in.
        self.assertEqual([], self.batch_lines(out))
        block = out.split("Commits authored upstream", 1)[1]
        for p in [first] + rest:
            self.assertIn(p, block)

    def test_batch_whose_range_holds_a_merge_of_our_own_main_stays_one_line(self):
        src = self.upstream_commits(3)
        self.r.git("switch", "-q", "-c", "backport")
        first = self.pick(src[0])
        self.r.git("switch", "-q", "main")
        self.r.commit("x.txt", "x\n", "feat: unrelated on main")
        self.r.git("switch", "-q", "backport")
        self.r.git("merge", "-q", "--no-ff", "-m", "merge main", "main")
        last = [self.pick(s) for s in src[1:]][-1]
        self.r.git("switch", "-q", "main")
        self.r.git("merge", "-q", "--no-ff", "-m", "Merge pull request #9 from x/backport", "backport")
        lines = self.batch_lines(self.gen(cfg([self.u4])))
        self.assertEqual(1, len(lines))
        self.assertIn("3 clean picks in %s^..%s" % (first, last), lines[0])

    def test_batch_without_one_upstream_ref_for_all_sources_is_listed_per_commit(self):
        self.r.git("switch", "-q", "-c", "side", "upstream")
        a = self.r.commit("sa.txt", "a\n", "upstream side a", UPSTREAM)
        self.r.git("tag", "upstream/side")
        self.r.git("switch", "-q", "upstream")
        b = self.r.commit("sb.txt", "b\n", "upstream main b", UPSTREAM)
        self.r.git("tag", "upstream/main")
        self.r.git("switch", "-q", "main")
        picks = [self.pick(a), self.pick(b)]
        out = self.gen(cfg([self.u4]))
        self.assertEqual([], self.batch_lines(out))
        block = out.split("Commits authored upstream", 1)[1]
        for p in picks:
            self.assertIn(p, block)

    def test_batch_names_the_earliest_created_upstream_ref(self):
        src = self.upstream_commits(2)
        self.r.git("tag", "-a", "-m", "early", "upstream/z-early", "upstream", day=1)
        self.r.git("tag", "-a", "-m", "late", "upstream/a-late", "upstream", day=2)
        self.r.git("tag", "-d", "upstream/v5")
        for s in src:
            self.pick(s)
        self.assertIn("from https://github.com/ONLYOFFICE/core z-early", self.batch_lines(self.gen(cfg([self.u4])))[0])

    def test_batch_skips_an_earlier_tag_holding_only_some_sources(self):
        src = self.upstream_commits(2)
        self.r.git("tag", "-d", "upstream/v5")
        self.r.git("tag", "-a", "-m", "early", "upstream/early", src[0], day=1)
        self.r.git("tag", "-a", "-m", "late", "upstream/late", src[1], day=2)
        for s in src:
            self.pick(s)
        self.assertIn("from https://github.com/ONLYOFFICE/core late", self.batch_lines(self.gen(cfg([self.u4])))[0])

    def test_batch_never_names_a_branch(self):
        src = self.upstream_commits(2)
        self.r.git("tag", "-d", "upstream/v5")
        picks = [self.pick(s) for s in src]
        c = cfg([self.u4])
        refs = ["refs/tags/upstream/*", "refs/heads/upstream"]
        out = render(collect(Git(self.r.dir), c, "HEAD", refs), c)
        self.assertEqual([], self.batch_lines(out))
        block = out.split("Commits authored upstream", 1)[1]
        for p in picks:
            self.assertIn(p, block)

    def test_nested_groups_fold_into_the_outer_directory(self):
        added = self.add_assets(["d/1.png", "d/2.png", "d/s/1.png", "d/s/2.png", "d/s/3.png",
                                 "d/s/t/1.png", "d/s/t/2.png", "e/x.png"], "feat: art")
        self.r.git("rm", "-q", "-r", "d")
        self.r.git("commit", "-q", "-m", "chore: drop d")
        dropped = self.r.git("rev-parse", "HEAD")
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["asset A all 7 files under d/ (png)", "asset A e/x.png"],
                         [line.strip() for line in self.entry(out, added).splitlines()[1:]])
        self.assertEqual(["asset D all 7 files under d/ (png)"],
                         [line.strip() for line in self.entry(out, dropped).splitlines()[1:]])

    def test_renamed_group_names_the_old_directory(self):
        self.add_assets(["old/%d.png" % i for i in range(5)], "feat: art")
        os.makedirs(os.path.join(self.r.dir, "new"))
        for i in range(5):
            self.r.git("mv", "old/%d.png" % i, "new/%d.png" % i)
        self.r.git("commit", "-q", "-m", "refactor: move")
        moved = self.r.git("rev-parse", "HEAD")
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["asset R all 5 files under new/ from old/ (png)"],
                         [line.strip() for line in self.entry(out, moved).splitlines()[1:]])

    def test_rename_out_and_delete_in_one_commit(self):
        self.add_assets(["old/%d.png" % i for i in range(8)], "feat: art")
        os.makedirs(os.path.join(self.r.dir, "new"))
        for i in range(4):
            self.r.git("mv", "old/%d.png" % i, "new/%d.png" % i)
        self.r.git("rm", "-q", *["old/%d.png" % i for i in range(4, 8)])
        self.r.git("commit", "-q", "-m", "refactor: move half, drop half")
        sha = self.r.git("rev-parse", "HEAD")
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["asset R all 4 files under new/ from old/ (png)", "asset D 4 of 8 files under old/ (png)"],
                         [line.strip() for line in self.entry(out, sha).splitlines()[1:]])
        # git shows the renamed-out paths as D unless the R group's directory is in the pathspec.
        self.assertEqual(8, self.r.git("show", "--format=", "--name-status", sha, "--", "old/").count("D\t"))
        self.assertEqual(4, self.r.git("show", "--format=", "--name-status", sha, "--", "old/", "new/").count("D\t"))
        self.assertIn("add the entry's R and C group directories and their \"from\" directories to check "
                      "an A or D group", out)

    def test_rename_in_and_add_in_one_commit(self):
        self.add_assets(["old/%d.png" % i for i in range(4)], "feat: art")
        os.makedirs(os.path.join(self.r.dir, "new"))
        for i in range(4):
            self.r.git("mv", "old/%d.png" % i, "new/%d.png" % i)
        self.add_assets(["new/x%d.png" % i for i in range(4)], "refactor: move in, add more")
        sha = self.r.git("rev-parse", "HEAD")
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["asset A 4 of 8 files under new/ (png)", "asset R 4 of 8 files under new/ from old/ (png)"],
                         [line.strip() for line in self.entry(out, sha).splitlines()[1:]])
        # git shows the renamed-in paths as A unless the R group's "from" directory is in the pathspec.
        self.assertEqual(8, self.r.git("show", "--format=", "--name-status", sha, "--", "new/").count("A\t"))
        self.assertEqual(4, self.r.git("show", "--format=", "--name-status", sha, "--", "new/", "old/").count("A\t"))

    def test_single_path_does_not_take_in_deeper_groups(self):
        sha = self.add_assets(["d/top.png", "d/s/1.png", "d/s/2.png", "d/s/3.png", "e/1.svg", "e/2.svg"], "feat: art")
        out = self.gen(cfg([self.u4]))
        self.assertEqual(["asset A d/top.png", "asset A all 3 files under d/s/ (png)", "asset A all 2 files under e/ (svg)"],
                         [line.strip() for line in self.entry(out, sha).splitlines()[1:]])

    def test_check_mode(self):
        c = os.path.join(self.r.dir, "rec.conf")
        subprocess.run(["git", "config", "-f", c, "record.name", "core"], check=True)
        for k, v in (("upstream.url", "https://github.com/ONLYOFFICE/core"),
                     ("record.commitUrlBase", "https://github.com/Euro-Office/core/commit/"),
                     ("upstream.baseline", self.u4)):
            subprocess.run(["git", "config", "-f", c, k, v], check=True)
        out = os.path.join(self.r.dir, "MODIFICATIONS.txt")
        self.assertEqual(0, main(["--repo", self.r.dir, "--config", c, "-o", out]))
        self.assertEqual(0, main(["--repo", self.r.dir, "--config", c, "--check", out]))
        self.r.commit("h.txt", "h\n", "feat: more")
        self.assertEqual(1, main(["--repo", self.r.dir, "--config", c, "--check", out]))

    def test_check_and_output_refuse_a_symlink(self):
        c = os.path.join(self.r.dir, "rec.conf")
        for k, v in (("record.name", "core"), ("upstream.url", "https://github.com/ONLYOFFICE/core"),
                     ("record.commitUrlBase", "https://github.com/Euro-Office/core/commit/"),
                     ("upstream.baseline", self.u4)):
            subprocess.run(["git", "config", "-f", c, k, v], check=True)
        target = os.path.join(self.r.dir, "outside.txt")
        with open(target, "w") as f:
            f.write("secret-target-line\n")
        link = os.path.join(self.r.dir, "MODIFICATIONS.txt")
        os.symlink(target, link)
        for extra in (["--check", link], ["--note", "--check", link], ["-o", link]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(2, main(["--repo", self.r.dir, "--config", c, *extra]), extra)
            self.assertNotIn("secret-target-line", err.getvalue(), extra)
        with open(target) as f:
            self.assertEqual("secret-target-line\n", f.read())

    def test_a_stale_check_prints_no_contents(self):
        c = os.path.join(self.r.dir, "rec.conf")
        for k, v in (("record.name", "core"), ("upstream.url", "https://github.com/ONLYOFFICE/core"),
                     ("record.commitUrlBase", "https://github.com/Euro-Office/core/commit/"),
                     ("upstream.baseline", self.u4)):
            subprocess.run(["git", "config", "-f", c, k, v], check=True)
        out = os.path.join(self.r.dir, "MODIFICATIONS.txt")
        with open(out, "w") as f:
            f.write("old-contents-line\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(1, main(["--repo", self.r.dir, "--config", c, "--check", out]))
        self.assertEqual("modrecord: %s is not the regenerated record\n" % out, err.getvalue())

    def test_note(self):
        c = os.path.join(self.r.dir, "rec.conf")
        for k, v in (("record.name", "core"), ("upstream.url", "https://github.com/ONLYOFFICE/core"),
                     ("record.commitUrlBase", "https://github.com/Euro-Office/core/commit/"),
                     ("upstream.baseline", self.u4)):
            subprocess.run(["git", "config", "-f", c, k, v], check=True)
        out = os.path.join(self.r.dir, "MODIFICATIONS.txt")
        self.assertEqual(0, main(["--repo", self.r.dir, "--config", c, "--note", "-o", out]))
        with open(out) as f:
            note = f.read()
        self.assertEqual(note.splitlines(), [
            "This program is based on the original ONLYOFFICE software developed by Ascensio System SIA.",
            "See LICENSE for the licence terms.",
            "",
            "Modifications to core",
            "The modifications made by the Euro-Office contributors are listed, with their dates, in the",
            "git history: https://github.com/Euro-Office/core/commits",
            "Release packages ship the full dated record as MODIFICATIONS.txt.",
        ])
        # Stable: new commits don't make it stale, and it is not the full record.
        self.r.commit("h.txt", "h\n", "feat: more")
        self.assertEqual(0, main(["--repo", self.r.dir, "--config", c, "--note", "--check", out]))
        self.assertEqual(1, main(["--repo", self.r.dir, "--config", c, "--check", out]))
        with open(out, "a") as f:
            f.write("extra\n")
        self.assertEqual(1, main(["--repo", self.r.dir, "--config", c, "--note", "--check", out]))


REAL = os.environ.get("MODRECORD_REAL_REPOS")  # a DocumentServer checkout with its submodules
# origin/main as of 2026-10-06, so the facts below don't move with main.
REF = {"core": "dc1dbd3d9a6aee421267b0b2a10ea3f16d3b9818", "sdkjs": "02eabee5ee83c2d56d71d9d08b6e988ab07c76e1",
       "web-apps": "08feb1f2a0c75d44761075f7ddb24871b9457ce5"}
CONFIGS = os.path.join(os.path.dirname(__file__), "..", "configs")


@unittest.skipUnless(REAL, "set MODRECORD_REAL_REPOS to the DocumentServer checkout to run")
class RealDataTest(unittest.TestCase):
    UPSTREAM_MERGES = {
        "core": {"5601910a132f066d89f3918fb65ae8ebae11aac3"},
        "sdkjs": {"b59ddcd22b01aa335655603c07ee2c591271879a", "ef8b8e8c2de311f72d0d1767ed036c20ac704aac",
                  "c339fcfc179ead821573c23d15e266008fa2c4d6"},
        "web-apps": {"f58e05275eac96bb4b93159d9b50f41f9e04c0d3", "7ca11c14ffbdf5bbd6f0b7ef5e1186b4f756a6d5"},
    }

    def record(self, repo):
        c = config_mod.load(os.path.join(CONFIGS, repo + ".conf"))
        git = Git(os.path.join(REAL, repo))
        refs = ["refs/remotes/onlyoffice-upstream/*", "refs/upstream-tags/*"]
        verify_baselines(git, c, REF[repo], refs)
        return collect(git, c, REF[repo], refs + ["refs/tags/upstream/*"]), c

    def test_upstream_merges_are_exactly_the_known_six(self):
        for repo, expected in self.UPSTREAM_MERGES.items():
            rec, _ = self.record(repo)
            self.assertEqual(expected, {m.sha for m in rec.upstream_merges}, repo)

    def test_core_196f0abed1_covers_both_hidden_lines(self):
        rec, _ = self.record("core")
        e = next(e for e in rec.entries if e.sha.startswith("196f0abed1"))
        self.assertIn(("M", "vcpkg.json"), e.changed)
        self.assertIn(("M", ".docker/core.bake.Dockerfile"), e.changed)

    LICENCE_COMMITS = {
        "core": ["b0e45b00cd", "2bd9fd5b4f", "e452acebeb"],
        "sdkjs": ["1a0b7cddc6", "244dcc62bb", "9ea562a65a"],
        "web-apps": ["f781c8ec30", "8ce2a2e53b", "f25c31868f"],
    }
    MERGES_WITH_OWN_CHANGES = {"core": 6, "sdkjs": 0, "web-apps": 24}

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", os.path.join(REAL, repo), *args], stdout=subprocess.PIPE,
                              check=True).stdout.decode()

    def test_every_commit_once_with_its_author_date(self):
        for repo in self.UPSTREAM_MERGES:
            rec, c = self.record(repo)
            expected = set(self.git(repo, "log", "--no-merges", "--date=short", "--format=%H %ad",
                                    REF[repo], "--not", *c.baselines).split("\n")) - {""}
            listed = [(e.sha, e.date) for e in rec.entries + rec.upstream_authored]
            listed += [(sha, self.git(repo, "log", "-1", "--date=short", "--format=%ad", sha).strip())
                       for b in rec.pick_batches for sha in b.shas]
            merges = set(self.git(repo, "rev-list", "--merges", REF[repo], "--not", *c.baselines).split())
            nonmerge = ["%s %s" % sd for sd in listed if sd[0] not in merges]
            self.assertEqual(len(nonmerge), len(set(nonmerge)), repo)
            self.assertEqual(expected, set(nonmerge), repo)
            self.assertEqual(self.MERGES_WITH_OWN_CHANGES[repo],
                             len([sd for sd in listed if sd[0] in merges]), repo)

    def test_licence_strip_commits_are_listed(self):
        for repo, shas in self.LICENCE_COMMITS.items():
            rec, _ = self.record(repo)
            listed = {e.sha[:10] for e in rec.entries}
            self.assertEqual(set(shas), set(shas) & listed, repo)

    def test_core_upstream_authored_block_is_the_17_plus_6_clean_picks(self):
        if not self.git("core", "for-each-ref", "refs/tags/upstream/").strip():
            self.skipTest("core lacks the refs/tags/upstream/* tags: git fetch origin 'refs/tags/upstream/*:refs/tags/upstream/*'")
        rec, c = self.record("core")
        picks = {"dd5b9c2bc1", "2044c29062", "170ac0f0be", "da0f62b925", "1d2ecf956e", "1c2b69c635"}
        self.assertEqual(set(c.upstream_authored), {e.sha for e in rec.upstream_authored})
        self.assertEqual([picks], [{sha[:10] for sha in b.shas} for b in rec.pick_batches])
        self.assertFalse(set(c.upstream_authored) & {e.sha for e in rec.entries})

    def test_no_name_tokens(self):
        # Any first or last name of four letters or more, not only full names.
        allow = {"euro", "office", "robot", "github", "renovate", "claude", "code", "dependabot"}
        for repo in self.UPSTREAM_MERGES:
            rec, c = self.record(repo)
            out = render(rec, c).lower()
            names = self.git(repo, "log", "--format=%an%n%cn", REF[repo], "--not", *c.baselines)
            tokens = {t for n in names.splitlines() if "[bot]" not in n
                      for t in re.split(r"[^\w]+", n.lower()) if len(t) >= 4} - allow
            leaked = sorted(t for t in tokens if re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(t), out))
            self.assertEqual([], leaked, repo)

    def test_no_personal_data(self):
        for repo in self.UPSTREAM_MERGES:
            rec, c = self.record(repo)
            out = render(rec, c).lower()
            for url in set(self.git(repo, "remote", "-v").split()[1::3]):
                self.assertNotIn(url.lower().removesuffix(".git"), out, repo)
            self.assertIsNone(re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", out), repo)
            base = " ".join("^" + b for b in c.baselines).split()
            names = subprocess.run(["git", "-C", os.path.join(REAL, repo), "log", "--format=%an%n%cn",
                                    REF[repo], *base], stdout=subprocess.PIPE, check=True)
            for name in set(names.stdout.decode().splitlines()):
                if len(name) >= 4 and name.lower() not in ("github",) and "[bot]" not in name \
                        and not name.lower().startswith("euro-office"):
                    self.assertNotIn(name.lower(), out, "%s leaks %s" % (repo, name))


if __name__ == "__main__":
    unittest.main()
