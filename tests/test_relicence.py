import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

from modrecord import config as config_mod
from modrecord.render import render_note
from tests.test_modrecord import Repo

ROOT = pathlib.Path(__file__).resolve().parent.parent
ASC_JS = "/*\n * Copyright (C) Ascensio System SIA 2009-2026\n */\n\nvar a = 1;\n"


class RelicenceConfTest(unittest.TestCase):
    # Record and note only: no upstream history to gate against (DocumentServer starts from our own root commit).
    RECORD_ONLY = {"DocumentServer"}

    def test_one_line_with_branch_pin_and_base_per_gated_record_config(self):
        rows = [line.split() for line in (ROOT / "relicence.conf").read_text().splitlines()
                if line.strip() and not line.startswith("#")]
        configs = {p.stem for p in (ROOT / "configs").glob("*.conf")}
        self.assertLessEqual(self.RECORD_ONLY, configs)
        self.assertEqual(sorted(r[0] for r in rows), sorted(configs - self.RECORD_ONLY))
        for row in rows:
            self.assertGreaterEqual(len(row), 4, row)

    def test_every_config_writes_its_note(self):
        for path in (ROOT / "configs").glob("*.conf"):
            self.assertIn("Modifications to %s\n" % path.stem, render_note(config_mod.load(str(path))), path)


class RelicenceScriptTest(unittest.TestCase):
    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.cleanup)
        self.tool = tempfile.mkdtemp(prefix="relicence-")
        self.addCleanup(shutil.rmtree, self.tool, True)
        shutil.copy(ROOT / "relicence.sh", self.tool)
        os.symlink(ROOT / "modrecord", os.path.join(self.tool, "modrecord"))
        r = self.repo
        r.commit("LICENSE", "AGPL\n", "upstream")
        base = r.commit("a.js", ASC_JS, "upstream code")
        r.git("tag", "upstream/v1")
        r.git("update-ref", "refs/remotes/origin/main", base)
        r.git("checkout", "-q", "-b", "licence/9.4-manual")
        r.commit("ours.js", "var ours = 1;\n", "feat: add ours")
        os.mkdir(os.path.join(self.tool, "configs"))
        with open(os.path.join(self.tool, "configs", "demo.conf"), "w") as f:
            f.write("[record]\n\tname = demo\n\tcommitUrlBase = https://example.org/c/\n"
                    "[upstream]\n\turl = https://example.org/up\n\tbaseline = %s\n\tauthorDomain = onlyoffice.com\n" % base)
        with open(os.path.join(self.tool, "relicence.conf"), "w") as f:
            f.write("demo main upstream/v1 upstream/v1\n")

    def run_script(self, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="A", GIT_AUTHOR_EMAIL="a@example.org",
                   GIT_COMMITTER_NAME="A", GIT_COMMITTER_EMAIL="a@example.org")
        return subprocess.run(["sh", os.path.join(self.tool, "relicence.sh"), *args],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).returncode

    def test_rebuilds_from_the_manual_branch_and_refuses_a_wrong_or_dirty_checkout(self):
        r = self.repo
        self.assertEqual(self.run_script("demo", r.dir), 0)
        self.assertEqual(r.git("log", "--format=%s", "origin/main..licence/9.4").splitlines(),
                         ["chore(license): add MODIFICATIONS.txt",
                          "chore(license): add Euro-Office notices to files we changed",
                          "feat: add ours"])
        self.assertIn("SPDX-License-Identifier: AGPL-3.0-only", r.git("show", "licence/9.4:ours.js"))
        note = r.git("show", "licence/9.4:MODIFICATIONS.txt")
        self.assertIn("git history: https://example.org/commits", note)
        self.assertNotIn("feat: add ours", note)
        # What a release generates over the note (mode: record): the full record, without the note's commit.
        full = subprocess.run(["python3", "-m", "modrecord", "--repo", r.dir, "--config",
                               os.path.join(self.tool, "configs", "demo.conf"), "--ref", "licence/9.4"],
                              cwd=ROOT, stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertIn("feat: add ours", full)
        self.assertIn("add Euro-Office notices", full)
        self.assertNotIn("add MODIFICATIONS.txt", full)
        head = r.git("rev-parse", "licence/9.4")
        os.mkdir(os.path.join(r.dir, "sub"))
        self.assertEqual(self.run_script("demo", os.path.join(r.dir, "sub")), 1)
        with open(os.path.join(r.dir, "stray"), "w") as f:
            f.write("x\n")
        self.assertEqual(self.run_script("demo", r.dir), 1)
        self.assertEqual(r.git("rev-parse", "licence/9.4"), head)
        self.assertEqual(self.run_script("nosuch", r.dir), 2)


if __name__ == "__main__":
    unittest.main()
