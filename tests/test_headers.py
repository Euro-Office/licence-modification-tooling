import io
import os
import contextlib
import subprocess
import sys
import unittest
from unittest import mock

from modrecord.headers import NEW_BLOCK, OUR_BLOCK, check, comment_style, header_lines, main, stamp_text
from modrecord.gitio import Git, GitError
from tests.test_modrecord import Repo

ASC = "Copyright (C) Ascensio System SIA 2009-2026"
JS_94 = "/*\n * %s\n *\n * Additional terms in the LICENSE file.\n */\n\nvar x = 1;\n" % ASC
PY_93 = ("#!/usr/bin/env python3\n# %s\n#\n# Pursuant to Section 7(b) of the License you must retain the original Product\n"
         "# logo when distributing the program. Pursuant to Section 7(e) we decline to\n# grant you any rights.\n\nprint(1)\n" % ASC)
# desktop-apps package/inno/defines.iss: a ';' comment, then Inno preprocessor lines naming the publisher.
ISS = '; -- Desktop Editors Defines --\n\n#define sCompanyName "X"\n#define sAppPublisher "%s"\n\n[Setup]\n'
HTML_94 = "<!DOCTYPE html>\n<!--\n  %s\n-->\n<p>hi</p>\n" % ASC


def build(r, files):
    """Commit files; the result is tagged as upstream, so it can serve as a --base."""
    for p, text in files.items():
        r.commit(p, text, "add %s" % p)
    r.git("tag", "-f", "upstream/base")
    return r.git("rev-parse", "HEAD")


class HeaderLinesTest(unittest.TestCase):
    def test_comment_styles(self):
        self.assertIn(" * " + ASC, header_lines(JS_94, "Ascensio"))
        self.assertIn("# " + ASC, header_lines(PY_93, "Ascensio"))  # after the shebang
        self.assertIn("  " + ASC, header_lines(HTML_94, "Ascensio"))  # after the DOCTYPE
        self.assertIsNone(header_lines("var x = 1; // " + ASC, "Ascensio"))  # not a leading header
        self.assertIsNone(header_lines("/* MIT, someone else */\n", "Ascensio"))
        self.assertIsNone(header_lines(ISS % "Ascensio System SIA", "Ascensio"))  # preprocessor, not a comment
        self.assertIn(" * " + ASC, header_lines("﻿" + JS_94, "Ascensio"))  # BOM


class LateHeaderTest(unittest.TestCase):
    def test_header_after_imports_and_string_templates(self):
        late = "import os\nimport sys\n\n# %s\n# Pursuant to Section 7(b)\n\nprint(1)\n" % ASC
        self.assertIn("# " + ASC, header_lines(late, "Ascensio"))
        # Header text inside a string literal (a template the script writes out) isn't this file's header.
        template = 'import os\nHEADER = """/*\n * %s\n */"""\n' % ASC
        self.assertIsNone(header_lines(template, "Ascensio"))


class GateTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.pin = build(self.r, {"LICENSE": "AGPL + terms\n", "a.js": JS_94, "tools/u.py": PY_93,
                                  "web/p.html": HTML_94})

    def tearDown(self):
        self.r.cleanup()

    def run_check(self, **kw):
        return check(self.r.dir, self.pin, "HEAD", **kw)

    def test_clean_merge_passes(self):
        # Our own line added alongside the upstream header is allowed.
        self.r.commit("a.js", JS_94.replace(" */\n", " * Modified by Euro-Office.\n */\n", 1), "ours")
        rep = self.run_check()
        self.assertEqual(3, rep.checked)
        self.assertEqual([], rep.not_preserved)
        self.assertFalse(rep.failed(set()))

    def test_altered_header_fails(self):
        self.r.commit("a.js", JS_94.replace(ASC, "Copyright (C) Euro-Office"), "rewrite header")
        rep = self.run_check()
        self.assertEqual(["a.js"], rep.not_preserved)
        self.assertTrue(rep.failed(set()))

    def test_clause_ours_fails_upstream_reported(self):
        self.r.commit("tests/run.js", "/*\n * %s\n * Pursuant to Section 7(b) of the License you must\n */\n" % ASC,
                      "restored 9.3 header")
        rep = self.run_check()
        self.assertEqual(["tests/run.js"], rep.ours["Pursuant to Section 7(b)"])
        self.assertEqual(["tools/u.py"], rep.upstream["Pursuant to Section 7(b)"])  # the pin ships it
        self.assertTrue(rep.failed(set()))
        self.assertFalse(rep.failed({"tests/run.js"}))  # --allow

    def test_kept_upstream_header_outside_the_pin(self):
        old = "/*\n * %s\n * Pursuant to Section 7(b) of the License you must\n */\n\nvar old = 1;\n" % ASC
        self.r.commit("old/kept.js", old, "upstream file upstream deleted before the pin")
        self.r.git("tag", "upstream/old")
        self.r.commit("old/other.js", old.replace("old = 1", "other = 1"), "ours, restored 9.3 header")
        kept = {"old/kept.js": "upstream/old"}
        rep = self.run_check(kept=kept)
        self.assertEqual(["old/other.js"], rep.ours["Pursuant to Section 7(b)"])  # unlisted still fails
        self.assertEqual([], rep.kept_wrong)
        self.assertTrue(rep.failed(set()))
        self.r.git("rm", "-q", "old/other.js")
        self.r.git("commit", "-q", "-m", "rm")
        self.assertFalse(self.run_check(kept=kept).failed(set()))
        # Our block after the header is fine; a header line lost or changed is not.
        self.r.commit("old/kept.js", old.replace(" */\n", " */\n\n/*\n * %s\n * %s\n */\n" % tuple(OUR_BLOCK), 1), "ours")
        self.assertFalse(self.run_check(kept=kept).failed(set()))
        self.r.commit("old/kept.js", old.replace(" * Pursuant to Section 7(b) of the License you must\n", ""), "strip")
        self.assertEqual(["old/kept.js"], self.run_check(kept=kept).kept_wrong)
        # A listed path the pin has, or one gone from the ref, fails too.
        self.assertEqual(["a.js", "gone.js"], self.run_check(kept={"a.js": "upstream/old", "gone.js": "upstream/old"}).kept_wrong)
        ours = self.r.git("rev-parse", "HEAD").strip()
        with self.assertRaises(GitError):  # the header must come from upstream
            self.run_check(kept={"old/kept.js": ours})

    def test_kept_headers_config(self):
        import tempfile
        from modrecord.headers import kept_headers
        from modrecord.config import ConfigError
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write("[headers]\n\tkeepHeader = dir/a file.js upstream/v9.3.1\n\tkeepHeader = b.js 0123abc\n")
        self.addCleanup(os.unlink, f.name)
        self.assertEqual({"dir/a file.js": "upstream/v9.3.1", "b.js": "0123abc"}, kept_headers(f.name))
        with open(f.name, "a") as g:
            g.write("\tkeepHeader = b.js upstream/v9.3.1\n")
        with self.assertRaises(ConfigError):
            kept_headers(f.name)

    def test_rebranded_preprocessor_lines_are_no_header(self):
        self.r.commit("package/defines.iss", ISS % "Ascensio System SIA", "upstream")
        pin = self.r.git("rev-parse", "HEAD")
        self.r.git("tag", "upstream/iss")
        self.r.commit("package/defines.iss", ISS % "Euro-Office", "rebrand")
        rep = check(self.r.dir, pin, fork=[pin])
        self.assertEqual(([], [], 1), (rep.not_preserved, rep.missing_block, rep.exempt))

    def test_licence_file(self):
        self.r.commit("LICENSE.txt", "old 9.3 licence\n", "stale")
        self.assertEqual(["extra LICENSE.txt (the pin has LICENSE)"], self.run_check().licence)
        self.r.git("rm", "-q", "LICENSE.txt")
        self.r.git("commit", "-q", "-m", "rm")
        self.r.commit("LICENSE", "changed\n", "edit")
        self.assertEqual(["LICENSE differs from the pin's"], self.run_check().licence)

    def test_exclude_is_never_read_or_reported(self):
        self.r.commit("apps/de/mobile/src/lib/x.jsx", "/* %s\n Pursuant to Section 7(b) */\n" % ASC, "excluded file")
        rep = self.run_check(excludes=["apps/*/mobile/src/**"])
        self.assertNotIn("apps/de/mobile/src/lib/x.jsx", rep.ours["Pursuant to Section 7(b)"])
        rep = self.run_check()  # covered when not excluded
        self.assertIn("apps/de/mobile/src/lib/x.jsx", rep.ours["Pursuant to Section 7(b)"])

    def test_cli_prints_paths_never_content(self):
        self.r.commit("a.js", JS_94.replace(ASC, "Copyright (C) Euro-Office"), "rewrite header")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--repo", self.r.dir, "--pin", self.pin, "--base", self.pin])
        self.assertEqual(1, code)
        self.assertIn("NOT PRESERVED a.js", out.getvalue())
        self.assertNotIn("Euro-Office", out.getvalue())
        self.assertNotIn("Ascensio", out.getvalue())


BLOCK = ("/*\n * SPDX-FileCopyrightText: Euro-Office contributors\n"
         " * Modified by Euro-Office contributors, see MODIFICATIONS.txt\n */\n")
SPDX = "// SPDX-License-Identifier: AGPL-3.0-only\n// SPDX-FileCopyrightText: Euro-Office contributors\n"
BODY = "".join("var v%d = %d;\n" % (k, k) for k in range(20))


class NoticeTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.pin = build(self.r, {"LICENSE": "AGPL\n", "a.js": JS_94 + BODY, "tools/u.py": PY_93,
                                  "web/p.html": HTML_94, "data.json": '{"a": 1}\n'})

    def tearDown(self):
        self.r.cleanup()

    def run_check(self):
        return check(self.r.dir, self.pin)

    def test_modified_needs_our_block_after_the_header(self):
        self.r.commit("a.js", JS_94 + BODY + "x();\n", "change")
        self.assertEqual(["a.js"], self.run_check().missing_block)
        stamped = JS_94.replace("\n\nvar x", "\n\n" + BLOCK + "\nvar x") + BODY + "x();\n"
        self.r.commit("a.js", stamped, "notice")
        rep = self.run_check()
        self.assertEqual(([], 1), (rep.missing_block, rep.changed))
        self.assertFalse(rep.failed(()))

    def test_header_only_change_and_exempt_files_need_nothing(self):
        self.r.commit("a.js", JS_94.replace(" */", " * SPDX-License-Identifier: AGPL-3.0-only\n */", 1) + BODY,
                      "header only")
        self.r.commit("data.json", '{"a": 2}\n', "data")
        self.r.commit("img.png", "\x89PNG\0binary", "new image")
        rep = self.run_check()
        self.assertEqual((0, 0, 2), (rep.changed, rep.new, rep.exempt))
        self.assertEqual([], rep.not_preserved)  # only an added line, so retention holds too

    def test_new_file_needs_the_spdx_pair(self):
        self.r.commit("new.js", "var ours = 1;\n", "new")
        rep = self.run_check()
        self.assertEqual(["new.js"], rep.missing_spdx)
        self.assertTrue(rep.failed(()))
        self.assertFalse(rep.failed(["new*.js"]))  # --allow takes globs
        self.r.commit("new.js", SPDX + "\nvar ours = 1;\n", "spdx")
        self.assertEqual([], self.run_check().missing_spdx)

    def test_a_file_naming_another_licence_gets_nothing(self):
        # Org-template MIT workflow, a /*! test header under AGPL-3.0-or-later.
        self.r.commit(".github/workflows/cc.yml", "# Template\n#\n# SPDX-License-Identifier: MIT\n\non: push\n", "mit")
        self.r.commit("test/t.js", "/*!\n * SPDX-License-Identifier: AGPL-3.0-or-later\n */\nvar t;\n", "test")
        # Ours, with the pair, though a later comment names Ascensio: new, done.
        self.r.commit("build/f.mjs", SPDX + "\n/**\n * default '%s'\n */\nvar f;\n" % ASC, "ours")
        # Half our pair is still missing the other half.
        self.r.commit("half.js", "// SPDX-License-Identifier: AGPL-3.0-only\nvar h;\n", "half")
        # Upstream's 9.4 header carries an SPDX line itself: a file we changed still needs our block,
        # at the pin (a.js) or not (later.js, deleted upstream since).
        self.r.commit("a.js", JS_94.replace(" */", " * SPDX-License-Identifier: AGPL-3.0-only\n */", 1) + BODY + "x();\n",
                      "change")
        self.r.commit("later.js", JS_94.replace(" */", " * SPDX-License-Identifier: AGPL-3.0-only\n */", 1) + "late();\n",
                      "upstream file not at the pin, changed")
        # ... and given our new-file pair instead of the block: still needs the block.
        self.r.commit("paired.js", JS_94.replace("var x = 1;\n", SPDX) + "".join("p%d();\n" % k for k in range(30)), "upstream file not at the pin, paired")
        rep = check(self.r.dir, self.pin, fork=[self.pin])
        self.assertEqual((["half.js"], ["a.js", "later.js", "paired.js"], 2, 2),
                         (rep.missing_spdx, rep.missing_block, rep.exempt, rep.new))

    def test_copy_out_of_upstream_is_a_modified_file(self):
        self.r.commit("split.js", JS_94 + BODY + "y();\n", "split out of a.js")
        rep = self.run_check()
        self.assertEqual((0, 1), (rep.new, rep.copied))
        self.assertEqual(["split.js"], rep.missing_block)
        self.r.commit("lost.js", BODY + "z();\n", "copied without its header")
        self.assertEqual(["lost.js"], self.run_check().copy_header_lost)


class MaskTest(unittest.TestCase):
    """Only the upstream header and our own block are masked; other comment-like lines at the top are code."""

    def test_preprocessor_css_and_directives_count(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        h = "/*\n * %s\n */\n#ifndef A_H\n#define A_H\n#define LIMIT 10\n\nint f(void);\n#endif\n" % ASC
        css = "/*\n * %s\n */\n#id { color: red; }\n" % ASC
        ts = '/// <reference path="a.d.ts" />\n' + JS_94
        base = build(r, {"a.h": h, "s.css": css, "t.ts": ts, "u.js": JS_94 + BODY, "plain.js": BODY})
        r.commit("a.h", h.replace("LIMIT 10", "LIMIT 99999"), "change a define")  # the review's repro
        r.commit("s.css", css.replace("red", "blue"), "change an #id rule")
        r.commit("t.ts", ts.replace("a.d.ts", "b.d.ts"), "change a /// directive")
        # Adding only our own block isn't a change of ours.
        r.commit("u.js", stamp_text("u.js", JS_94 + BODY, OUR_BLOCK, "Ascensio"), "our block only")
        r.commit("plain.js", stamp_text("plain.js", BODY, NEW_BLOCK, "Ascensio"), "the SPDX pair only")
        rep = check(r.dir, base, fork=[base])
        self.assertEqual((["a.h", "s.css", "t.ts"], 3), (rep.missing_block, rep.changed))


class StampTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.pin = build(self.r, {"a.js": JS_94 + BODY, "tools/u.py": PY_93, "web/p.html": HTML_94,
                                  "plain.js": BODY, "LICENSE": "AGPL\n"})
        self.r.commit("a.js", JS_94 + BODY + "x();\n", "change")
        self.r.commit("tools/u.py", PY_93 + "print(2)\n", "change")
        self.r.commit("web/p.html", HTML_94 + "<p>more</p>\n", "change")
        self.r.commit("plain.js", "\ufeff" + BODY + "x();\n", "change, no header")
        self.r.commit("new.py", "#!/usr/bin/env python3\nprint(1)\n", "new")

    def tearDown(self):
        self.r.cleanup()

    def stamp(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(0, main(["--repo", self.r.dir, "--pin", self.pin, "--base", self.pin, "--stamp"]))
        return self.r.git("status", "--porcelain")

    def test_stamp_makes_the_gate_pass_and_is_idempotent(self):
        self.assertTrue(check(self.r.dir, self.pin).failed(()))
        self.assertEqual(5, len(self.stamp().splitlines()))
        diff = self.r.git("diff", "-U0", "--", ".", ":!plain.js")  # plain.js: the BOM moves up
        self.assertNotIn("\n-", diff.replace("\n--- ", ""))  # only adds lines
        with open(os.path.join(self.r.dir, "tools/u.py")) as f:
            self.assertTrue(f.read().startswith(PY_93.split("\n\n")[0] + "\n\n# SPDX-FileCopyrightText"))
        with open(os.path.join(self.r.dir, "new.py")) as f:
            self.assertTrue(f.read().startswith("#!/usr/bin/env python3\n# SPDX-License-Identifier"))
        with open(os.path.join(self.r.dir, "plain.js"), encoding="utf-8") as f:
            self.assertTrue(f.read().startswith("\ufeff/*\n * SPDX-FileCopyrightText"))
        before = self.r.git("diff")
        self.stamp()
        self.assertEqual(before, self.r.git("diff"))  # second run on the same tree: no change
        self.r.git("commit", "-q", "-am", "stamp")
        self.assertEqual("", self.stamp())
        rep = check(self.r.dir, self.pin)
        self.assertEqual(([], [], []), (rep.missing_block, rep.missing_spdx, rep.not_preserved))
        self.assertFalse(rep.failed(()))


def quiet_main(argv):
    with contextlib.redirect_stdout(io.StringIO()):
        return main(argv)


class StampFailsTest(unittest.TestCase):
    def test_stamp_writes_but_still_fails_other_gates(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        pin = build(r, {"a.js": JS_94 + BODY, "b.js": JS_94 + BODY})
        r.commit("a.js", JS_94.replace(ASC, "Copyright (C) Euro-Office") + BODY, "rewrite header")
        r.commit("b.js", JS_94 + BODY + "x();\n", "ours")
        self.assertEqual(1, quiet_main(["--repo", r.dir, "--pin", pin, "--base", pin, "--stamp"]))
        self.assertIn("b.js", r.git("diff", "--name-only").splitlines())


class GithubAnnotationTest(unittest.TestCase):
    def test_one_error_per_failing_path_and_a_hint_for_an_old_header(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        pin = build(r, {"LICENSE": "AGPL\n", "a.js": JS_94 + BODY})
        r.commit("a.js", JS_94 + BODY + "x();\n", "ours, no block")
        r.commit("tools/gone.py", PY_93, "a pick brings back a file we removed, with its 9.3 header")
        r.commit("dir,1/n.js", "var n = 1;\n", "new, no SPDX pair")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--repo", r.dir, "--pin", pin, "--base", pin, "--github"])
        self.assertEqual(1, code)
        errors = [line for line in out.getvalue().splitlines() if line.startswith("::error")]
        self.assertTrue(any(e.startswith("::error file=a.js::") and "Euro-Office block" in e for e in errors))
        self.assertTrue(any(e.startswith("::error file=dir%2C1/n.js::new file") for e in errors))
        old = [e for e in errors if e.startswith("::error file=tools/gone.py::")]
        self.assertEqual(1, len(old))  # one per path, the old header first, though it misses our block too
        self.assertIn("pre-9.4 upstream header", old[0])
        self.assertIn("git rm it again", old[0])
        self.assertIn("hint: OURS", out.getvalue())
        # Without --github the output has no workflow commands; an allowed path gets none either.
        self.assertNotIn("::error", run_main(["--repo", r.dir, "--pin", pin, "--base", pin]))
        self.assertNotIn("a.js::", run_main(["--repo", r.dir, "--pin", pin, "--base", pin, "--github", "--allow", "a.js"]))


def run_main(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        main(argv)
    return out.getvalue()


class CherryPickedPinTest(unittest.TestCase):
    """The pin is upstream's header-rewrite commit, cherry-picked with -x, so HEAD doesn't descend from it."""

    def test_pin_not_an_ancestor(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        js_93 = JS_94.replace("Additional terms in the LICENSE file.", "Pursuant to Section 7(b) old terms.")
        base = build(r, {"a.js": js_93 + BODY, "gone.js": JS_94 + "var g = 1;\n", "LICENSE": "AGPL\n"})
        r.git("switch", "-q", "-c", "upstream")
        r.git("rm", "-q", "gone.js")
        r.commit("a.js", JS_94 + BODY, "upstream: rewrite headers, drop gone.js")
        pin = r.git("rev-parse", "HEAD")
        r.git("tag", "upstream/v9.4-licence", pin)
        r.git("switch", "-q", "main")
        r.commit("a.js", js_93 + BODY + "x();\n", "ours")
        r.commit("new.js", "var ours = 1;\n", "ours, new")
        r.git("cherry-pick", "-x", "-X", "theirs", pin)
        r.git("checkout", "HEAD~1", "--", "gone.js")
        r.git("commit", "-q", "-m", "keep gone.js")
        self.assertFalse(Git(r.dir).is_ancestor(pin, "HEAD"))
        rep = check(r.dir, pin, fork=[base])
        # gone.js: upstream deleted it, we restored it, so it's ours and needs the block.
        self.assertEqual(([], ["a.js", "gone.js"], ["new.js"], ["gone.js"]),
                         (rep.not_preserved, rep.missing_block, rep.missing_spdx, rep.upstream_not_at_pin))
        self.assertEqual(0, quiet_main(["--repo", r.dir, "--pin", pin, "--base", base, "--stamp"]))
        self.assertEqual({"a.js", "gone.js", "new.js"}, set(r.git("diff", "--name-only").splitlines()))
        r.git("commit", "-q", "-am", "stamp")
        self.assertFalse(check(r.dir, pin, fork=[base]).failed(()))


class ForkBaseTest(unittest.TestCase):
    """--base: a file needs our notice only if a commit of ours, not a clean upstream pick, changed it."""

    def setUp(self):
        self.r = r = Repo()
        self.addCleanup(r.cleanup)
        files = {p: JS_94 + BODY.replace("var", "var " + p[0]) for p in ("a.js", "b.js", "c.js", "d.js", "h.js",
                                                                       "m.js", "q.js", "r.js", "s.js")}
        files["plain.js"] = BODY
        self.base = build(r, files)
        r.git("switch", "-q", "-c", "upstream")
        r.commit("b.js", files["b.js"] + "upstream_b();\n", "upstream only")
        r.commit("h.js", files["h.js"] + "upstream_h();\n", "upstream only")
        r.git("rm", "-q", "plain.js")
        r.git("commit", "-q", "-m", "upstream drops plain.js")
        self.pin = r.git("rev-parse", "HEAD")
        u_c = r.commit("c.js", files["c.js"] + "upstream_c();\n", "picked cleanly")
        u_d = r.commit("d.js", files["d.js"] + "upstream_d();\n", "picked with an edit")
        r.git("mv", "r.js", "r2.js")
        r.git("commit", "-q", "-m", "upstream renames r.js")
        u_r = r.git("rev-parse", "HEAD")
        r.git("rm", "-q", "q.js")
        r.git("commit", "-q", "-m", "upstream drops q.js")
        u_q = r.commit("q.js", JS_94 + "var q = 2;\n", "upstream brings q.js back, rewritten")
        r.git("tag", "upstream/v1")
        r.git("switch", "-q", "main")
        r.commit("a.js", files["a.js"] + "ours();\n", "ours")
        r.git("cherry-pick", "-x", u_c)
        r.git("cherry-pick", "-n", u_d)
        r.commit("d.js", files["d.js"] + "upstream_d();\nadapted();\n",
                 "picked with an edit\n\n(cherry picked from commit %s)" % u_d)
        r.commit("h.js", files["h.js"].replace(" */", " * SPDX-License-Identifier: AGPL-3.0-only\n */", 1),
                 "ours, header only")
        r.commit("plain.js", BODY + "ours();\n", "ours, on a file upstream dropped since")
        r.commit("r.js", files["r.js"] + "ours();\n", "ours, before upstream renames it")
        r.git("cherry-pick", "-x", u_r)
        r.commit("q.js", files["q.js"] + "ours();\n", "ours, then deleted")
        r.git("rm", "-q", "q.js")
        r.git("commit", "-q", "-m", "ours: drop q.js")
        r.git("cherry-pick", "-x", u_q)
        r.git("switch", "-q", "-c", "feature")
        side = r.commit("s.js", files["s.js"] + "side();\n", "ours, on a side branch that is never merged")
        r.git("switch", "-q", "main")
        r.git("cherry-pick", "-x", side)
        r.git("switch", "-q", "-c", "pr")
        r.commit("a.js", files["a.js"] + "ours();\nmore();\n", "ours, in a PR")
        r.git("switch", "-q", "main")
        r.git("merge", "-q", "--no-ff", "--no-commit", "pr")
        for p, text in (("m.js", files["m.js"] + "in_the_merge();\n"),
                        ("b.js", files["b.js"].replace(" */", " * header line added in the merge\n */", 1))):
            with open(os.path.join(r.dir, p), "w") as f:
                f.write(text)
            r.git("add", p)
        r.git("commit", "-q", "-m", "Merge pull request #1 from pr")

    def test_only_our_changes_need_the_notice(self):
        rep = check(self.r.dir, self.pin, fork=[self.base])
        # a: ours. b: a header-only change, but made in a merge, which counts unmasked. d: adapted
        # pick. m: changed in a merge. plain: at the base, not new. r2: ours, renamed by a later
        # clean pick. s: picked from our own branch, not from upstream.
        # Not: c (clean pick), h (header-only change of ours), q (ours, deleted, then a clean pick).
        self.assertEqual(["a.js", "b.js", "d.js", "m.js", "plain.js", "r2.js", "s.js"], rep.missing_block)
        self.assertEqual(([], 3), (rep.missing_spdx, rep.upstream_only))
        self.assertIn("c.js", check(self.r.dir, self.pin).missing_block)  # what a tree diff alone gets wrong
        self.assertEqual(0, quiet_main(["--repo", self.r.dir, "--pin", self.pin, "--base", self.base, "--stamp"]))
        self.assertEqual(rep.missing_block, self.r.git("diff", "--name-only").splitlines())

    def test_missing_pick_source_counts_as_ours_with_a_warning(self):
        # desktop-apps: our own picks from a contributor branch that isn't fetched.
        c = self.r.git("show", "HEAD:c.js")
        self.r.commit("c.js", c + "more();\n", "x\n\n(cherry picked from commit %s)" % ("f" * 40))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(1, quiet_main(["--repo", self.r.dir, "--pin", self.pin, "--base", self.base]))
        self.assertIn("warning", err.getvalue())
        self.assertIn("f" * 40, err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertIn("c.js", check(self.r.dir, self.pin, fork=[self.base]).missing_block)


class LineageTest(unittest.TestCase):
    """What is ours must not depend on the order the log walks parallel branches in."""

    def setUp(self):
        self.r = Repo()
        self.addCleanup(self.r.cleanup)
        self.base = build(self.r, {"a.js": JS_94 + BODY, "x.js": JS_94 + BODY})

    def test_delete_and_modify_on_two_branches_merged_keeping_the_file(self):
        r = self.r
        r.git("switch", "-q", "-c", "drop")
        r.git("rm", "-q", "x.js")
        r.git("commit", "-q", "-m", "ours: drop x.js")
        r.git("switch", "-q", "-c", "edit", self.base)
        r.commit("x.js", JS_94 + BODY + "x();\n", "ours: change x.js")
        for first, second in (("drop", "edit"), ("edit", "drop")):
            with self.subTest(first=first):
                r.git("switch", "-q", "-C", "main", self.base)
                r.git("merge", "-q", "--no-ff", "-m", "Merge " + first, first)
                with contextlib.suppress(subprocess.CalledProcessError):  # modify/delete conflict
                    r.git("merge", "-q", "--no-ff", "--no-commit", second)
                r.git("checkout", "edit", "--", "x.js")
                r.git("commit", "-q", "-m", "Merge %s, keeping x.js" % second)
                self.assertEqual(["x.js"], check(r.dir, self.base, fork=[self.base]).missing_block)

    def test_upstream_rename_on_main_while_a_pr_changes_the_old_path(self):
        r = self.r
        r.git("switch", "-q", "-c", "upstream")
        r.git("mv", "a.js", "a2.js")
        r.git("commit", "-q", "-m", "upstream renames a.js")
        r.git("tag", "upstream/v1")
        r.git("switch", "-q", "-c", "pr", self.base)
        r.commit("a.js", JS_94 + BODY + "ours();\n", "ours, on the old path")
        r.git("switch", "-q", "main")
        r.git("cherry-pick", "-x", "upstream")
        r.git("merge", "-q", "--no-ff", "-m", "Merge pr", "pr")
        self.assertEqual(["a2.js"], check(r.dir, self.base, fork=[self.base]).missing_block)

    def test_merged_delete_then_a_clean_pick_brings_the_file_back(self):
        r = self.r
        r.git("switch", "-q", "-c", "upstream")
        r.commit("x.js", JS_94 + BODY + "up();\n", "upstream changes x.js")
        r.git("rm", "-q", "a.js")
        r.git("commit", "-q", "-m", "upstream drops a.js")
        source = r.commit("a.js", JS_94 + BODY + "up2();\n", "upstream brings a.js back")
        r.git("tag", "upstream/v1")
        r.git("switch", "-q", "-c", "edit", self.base)
        r.commit("a.js", JS_94 + BODY + "ours();\n", "ours: change a.js")
        r.git("switch", "-q", "main")
        r.git("merge", "-q", "--no-ff", "-m", "Merge edit", "edit")
        r.git("switch", "-q", "-c", "drop")
        r.git("rm", "-q", "a.js")
        r.git("commit", "-q", "-m", "ours: drop a.js")
        r.git("switch", "-q", "main")
        r.commit("x.js", JS_94 + BODY + "main();\n", "ours, so the merge isn't a fast-forward")
        r.git("merge", "-q", "--no-ff", "-m", "Merge drop", "drop")
        r.git("cherry-pick", "-x", source)
        self.assertEqual(["x.js"], check(r.dir, self.base, fork=[self.base]).missing_block)

    def test_our_rename_then_a_rewrite_is_not_a_new_file(self):
        for edit_first in (False, True):
            with self.subTest(edit_first=edit_first):
                self.r.git("reset", "-q", "--hard", self.base)
                self._rename_then_rewrite(edit_first)

    def _rename_then_rewrite(self, edit_first):
        r = self.r
        if edit_first:  # a.js is ours before the rename, so the rename must keep its original name
            r.commit("a.js", JS_94 + BODY + "ours();\n", "ours: edit")
        r.git("mv", "a.js", "b.js")
        r.git("commit", "-q", "-m", "ours: rename")
        r.commit("b.js", SPDX + "".join("let w%d = %d;\n" % (k, k) for k in range(30)), "ours: rewrite, header gone")
        rep = check(r.dir, self.base, fork=[self.base])
        self.assertEqual((0, ["b.js"], ["b.js"]), (rep.new, rep.copy_header_lost, rep.missing_block))
        self.assertTrue(rep.failed(()))


class QuotedPathTest(unittest.TestCase):
    def test_path_git_would_quote(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        base = build(r, {'say "hi".js': JS_94 + BODY, "back\\slash.js": JS_94 + BODY})
        r.commit('say "hi".js', JS_94 + BODY + "x();\n", "ours")
        r.commit("back\\slash.js", JS_94 + BODY + "x();\n", "ours")
        self.assertEqual(["back\\slash.js", 'say "hi".js'], check(r.dir, base, fork=[base]).missing_block)


class PickPatchIdTest(unittest.TestCase):
    def setUp(self):
        self.r = r = Repo()
        self.addCleanup(r.cleanup)
        self.py = PY_93 + "x = 1\n"
        self.base = build(r, {"t.py": self.py, "u.py": self.py})
        r.git("switch", "-q", "-c", "upstream")
        self.source = r.commit("t.py", self.py + "if x:\n    a()\n    b()\n", "upstream")

    def test_reindented_pick_is_ours(self):
        r = self.r
        r.git("switch", "-q", "main")
        r.commit("t.py", self.py + "if x:\n    a()\nb()\n",
                 "picked, b() moved out of the if\n\n(cherry picked from commit %s)" % self.source)
        r.git("tag", "upstream/v1", self.source)
        self.assertEqual(["t.py"], check(r.dir, self.base, fork=[self.base]).missing_block)

    def test_picked_merge_counts_by_its_first_parent_diff(self):
        r = self.r
        r.git("switch", "-q", "-c", "side", self.base)
        r.commit("u.py", self.py + "d()\n", "upstream, on a side branch")
        r.git("switch", "-q", "upstream")
        r.git("merge", "-q", "--no-ff", "-m", "upstream merge", "side")
        r.git("tag", "upstream/v1")
        r.git("switch", "-q", "main")
        r.git("cherry-pick", "-x", "-m", "1", "upstream")
        rep = check(r.dir, self.base, fork=[self.base])
        self.assertEqual(([], 1), (rep.missing_block, rep.upstream_only))


    def test_pick_without_its_upstream_predecessor_is_clean(self):
        r = self.r
        r.git("switch", "-q", "main")
        lines = "".join("%s()\n" % c for c in "abcdef")
        r.commit("u.py", self.py + lines, "upstream, before the fork")
        base = r.git("rev-parse", "HEAD")
        r.git("switch", "-q", "-c", "up")
        r.commit("u.py", self.py + lines.replace("c()", "C1()"), "up1")
        up2 = r.commit("u.py", self.py + lines.replace("c()", "C1()").replace("e()", "E2()"), "up2")
        r.git("tag", "upstream/v2", up2)
        r.git("switch", "-q", "-")
        r.git("cherry-pick", "-x", up2)
        rep = check(r.dir, base, fork=[base])
        self.assertEqual(([], 1), (rep.missing_block, rep.upstream_only))

    def test_pick_with_a_conflict_is_ours_only_in_the_conflicted_path(self):
        r = self.r
        r.git("switch", "-q", "main")
        r.commit("u.py", self.py.replace("x = 1", "x = 3"), "ours")
        r.git("switch", "-q", "-c", "up2", self.base)
        r.commit("t.py", self.py + "t()\n", "unused")
        r.git("mv", "t.py", "t2.py")
        with open(os.path.join(r.dir, "u.py"), "w") as f:
            f.write(self.py.replace("x = 1", "x = 2"))
        r.git("commit", "-q", "-a", "--amend", "-m", "upstream, two files, one renamed")
        r.git("tag", "upstream/v1")
        r.git("switch", "-q", "main")
        with contextlib.suppress(subprocess.CalledProcessError):  # u.py: both changed x
            r.git("cherry-pick", "-x", "up2")
        with open(os.path.join(r.dir, "u.py"), "w") as f:
            f.write(self.py.replace("x = 1", "x = 2  # was 3"))
        r.git("add", "u.py")
        r.git("-c", "core.editor=true", "cherry-pick", "--continue")
        self.assertIn("cherry picked from commit", r.git("log", "-1", "--format=%B"))
        # t2.py is upstream's: its part of the pick's diff, a rename with an edit, is the source's.
        self.assertEqual(["u.py"], check(r.dir, self.base, fork=[self.base]).missing_block)

    def test_conflicted_pick_of_paths_git_quotes(self):
        r = self.r
        names = ['q"uote.py', "back\\slash.py", "tab\tname.py"]
        r.git("switch", "-q", "main")
        for p in names:
            r.commit(p, self.py, "add %s" % p)
        base = r.git("rev-parse", "HEAD")
        r.commit("u.py", self.py.replace("x = 1", "x = 3"), "ours")
        r.git("switch", "-q", "-c", "up2", base)
        for p in names:
            with open(os.path.join(r.dir, p), "a") as f:
                f.write("up()\n")
        r.git("mv", "t.py", 'r"en.py')
        with open(os.path.join(r.dir, "u.py"), "w") as f:
            f.write(self.py.replace("x = 1", "x = 2"))
        r.git("commit", "-q", "-a", "-m", "upstream, quoted names")
        r.git("tag", "upstream/v1")
        r.git("switch", "-q", "main")
        with contextlib.suppress(subprocess.CalledProcessError):  # u.py: both changed x
            r.git("cherry-pick", "-x", "up2")
        with open(os.path.join(r.dir, "u.py"), "w") as f:
            f.write(self.py.replace("x = 1", "x = 2  # was 3"))
        r.git("add", "u.py")
        r.git("-c", "core.editor=true", "cherry-pick", "--continue")
        self.assertEqual(["u.py"], check(r.dir, base, fork=[base]).missing_block)

    def test_pick_of_our_own_clean_pick_is_ours(self):
        r = self.r
        r.git("tag", "upstream/v1", self.source)
        r.git("switch", "-q", "-c", "b1", self.base)
        r.git("cherry-pick", "-x", self.source)
        ours = r.git("rev-parse", "HEAD")
        r.git("switch", "-q", "-c", "b2", self.base)
        r.git("cherry-pick", "-x", ours)  # its source is our commit, not upstream's
        r.git("switch", "-q", "main")
        r.git("merge", "-q", "--no-ff", "-m", "merge b1", "b1")
        r.git("merge", "-q", "--no-ff", "-m", "merge b2", "b2")
        self.assertEqual(["t.py"], check(r.dir, self.base, fork=[self.base]).missing_block)


class CrashExitTest(unittest.TestCase):
    def test_crash_exits_2_not_gate_failed(self):
        with mock.patch("modrecord.headers.check", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, quiet_main(["--repo", ".", "--pin", "HEAD", "--base", "HEAD"]))


class BaseNotAncestorTest(unittest.TestCase):
    def test_base_off_the_ref_is_an_error(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        base = build(r, {"a.js": JS_94 + BODY})
        r.git("switch", "-q", "-c", "elsewhere")
        stray = r.commit("a.js", JS_94 + BODY + "x();\n", "not on main")
        r.git("switch", "-q", "main")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(2, quiet_main(["--repo", r.dir, "--pin", base, "--base", base, "--base", stray]))
        self.assertIn("--base %s is not an ancestor of HEAD" % stray, err.getvalue())

    def test_base_off_upstream_is_an_error(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        base = build(r, {"a.js": JS_94 + BODY})
        ours = r.commit("a.js", JS_94 + BODY + "x();\n", "ours")
        r.commit("a.js", JS_94 + BODY + "y();\n", "ours too")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(2, quiet_main(["--repo", r.dir, "--pin", base, "--base", ours]))
        self.assertIn("--base %s is not reachable from an upstream ref" % ours, err.getvalue())
        self.assertEqual(1, quiet_main(["--repo", r.dir, "--pin", base, "--base", base]))


class SeveralBasesTest(unittest.TestCase):
    """Like server: our copy of 9.3.1 is a second root, merged into main."""

    def setUp(self):
        self.r = r = Repo()
        self.addCleanup(r.cleanup)
        self.base = build(r, {"a.js": JS_94 + BODY, "y.js": BODY})
        r.git("switch", "-q", "--orphan", "copy")
        r.commit("x.js", JS_94 + "var x = 1;\n", "our copy of upstream")
        self.copy = r.commit("x.js", JS_94 + "var x = 2;\n",
                             "a pick in the copy\n\n(cherry picked from commit %s)" % ("f" * 40))
        r.git("update-ref", "refs/upstream-tags/copy", self.copy)  # how server marks its copy as upstream
        r.git("switch", "-q", "-f", "main")
        r.git("merge", "-q", "--allow-unrelated-histories", "-m", "merge the copy", "copy")
        r.commit("a.js", JS_94 + BODY + "ours();\n", "ours")
        r.commit("y.js", BODY + "ours();\n", "ours, on a file only one base has")

    def test_commits_reachable_from_any_base_are_not_ours(self):
        # The copy's pick source is missing, but the copy is a base, so its commits are never read.
        self.assertEqual(["a.js", "y.js"], check(self.r.dir, self.base, fork=[self.base, self.copy]).missing_block)
        with contextlib.redirect_stderr(io.StringIO()):  # with one base, the copy's commits are ours
            self.assertIn("x.js", check(self.r.dir, self.base, fork=[self.base]).missing_block)

    def test_new_means_new_to_every_base(self):
        # y.js: absent at the pin (the copy), present at one base: a changed upstream file, not a new one.
        for forks in ([self.base, self.copy], [self.copy, self.base]):
            rep = check(self.r.dir, self.copy, fork=forks)
            self.assertEqual(([], ["a.js", "y.js"]), (rep.missing_spdx, rep.missing_block), forks)


class StrippedHeaderOffThePinTest(unittest.TestCase):
    """Like server AdminPanel: upstream files only a base has, whose header we cut and nothing else."""

    def test_dropping_header_lines_needs_our_block(self):
        r = Repo()
        self.addCleanup(r.cleanup)
        old = "# %s\n#\n# You can contact Ascensio System SIA at Riga.\n\nprint(1)\n" % ASC
        base = build(r, {"cut.py": old, "kept.py": old.replace("print(1)", "print(2)"), "a b.py": old,
                         "a.js": JS_94 + BODY})
        r.git("rm", "-q", "cut.py", "kept.py", "a b.py")
        r.git("commit", "-q", "-m", "upstream drops them")
        pin = r.git("rev-parse", "HEAD")
        r.git("tag", "upstream/pin")
        r.git("switch", "-q", "-c", "ours", base)
        r.commit("cut.py", "\n".join(ln for ln in old.splitlines() if "contact" not in ln) + "\n", "strip a clause")
        r.commit("own.js", "/*\n * %s\n * %s\n */\nx;\n" % tuple(NEW_BLOCK), "our own file")
        # kept.py: upstream's own header rewrite, picked cleanly, isn't ours.
        r.git("switch", "-q", "-c", "up", base)
        u = r.commit("kept.py", old.replace("Riga", "Riga, Latvia"), "upstream rewrites the header")
        r.git("tag", "upstream/later")
        r.git("switch", "-q", "ours")
        r.git("cherry-pick", "-x", u)
        # "a b.py": written by a pick whose upstream source lacks the path, so the base decides.
        with open(os.path.join(r.dir, "a b.py"), "w") as f:
            f.write("\n".join(ln for ln in old.splitlines() if "contact" not in ln) + "\n")
        r.git("add", "a b.py")
        r.git("commit", "-q", "-m", "adapted\n\n(cherry picked from commit %s)" % pin)
        rep = check(r.dir, pin, fork=[base])
        self.assertEqual((["a b.py", "cut.py"], []), (rep.missing_block, rep.missing_spdx))
        self.assertEqual(0, quiet_main(["--repo", r.dir, "--pin", pin, "--base", base, "--stamp"]))
        self.assertEqual(["a b.py", "cut.py"], r.git("diff", "--name-only").splitlines())
        r.git("commit", "-qam", "stamp")
        self.assertEqual([], check(r.dir, pin, fork=[base]).missing_block)


REUSE_HEAD = "# SPDX-License-Identifier: AGPL-3.0-only\n# SPDX-FileCopyrightText: Euro-Office contributors\nversion = 1\n"


@unittest.skipUnless(sys.version_info >= (3, 11), "REUSE.toml needs tomllib")
class ReuseTomlTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo()
        self.addCleanup(self.r.cleanup)
        self.base = build(self.r, {"a.js": JS_94 + BODY, "cef/x.cc": "// BSD, someone else\nint x;\n"})

    def test_annotated_paths_are_never_stamped_or_gated(self):
        # desktop-sdk's CEF copy: BSD sources must not get our AGPL notices.
        r, base = self.r, self.base
        r.commit("cef/x.cc", "// BSD, someone else\nint x = 1;\n", "ours, in vendored code")
        r.commit("cef/y.cc", "// BSD, someone else\nint y;\n", "new vendored file")
        r.commit("cef/z.js", "/* Pursuant to Section 7(b) */\n", "vendored hit")
        r.commit("ci/ps/run.sh", "echo\n", "listed alone")
        r.commit("src/deep/g.js", "var g;\n", "REUSE's ** without a slash crosses directories")
        self.assertEqual(1, quiet_main(["--repo", r.dir, "--pin", base, "--base", base]))
        r.commit("REUSE.toml", REUSE_HEAD + '\n[[annotations]]\npath = ["cef/**", "src/**.js"]\nSPDX-License-Identifier = "BSD-3-Clause"\n'
                 '\n[[annotations]]\npath = "ci/*/run.sh"\nSPDX-License-Identifier = "AGPL-3.0-only"\n', "annotate")
        self.assertEqual(0, quiet_main(["--repo", r.dir, "--pin", base, "--base", base, "--stamp"]))
        self.assertEqual("", r.git("status", "--porcelain"))

    def test_catch_all_or_malformed_is_an_error(self):
        for body in ('[[annotations]]\npath = "**"\n', '[[annotations]]\npath = 3\n', "annotations = 'x'\n", "[[x\n"):
            self.r.commit("REUSE.toml", REUSE_HEAD + body, "annotate")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(2, quiet_main(["--repo", self.r.dir, "--pin", self.base, "--base", self.base]), body)
            self.assertIn("REUSE.toml", err.getvalue())
            self.assertNotIn("internal error", err.getvalue())
        # Narrow globs that match a probe path are fine.
        for glob in ("*", "x/**", "**/x", "**/*.z"):
            self.r.commit("REUSE.toml", REUSE_HEAD + '[[annotations]]\npath = "%s"\n' % glob, "annotate")
            self.assertNotEqual(2, quiet_main(["--repo", self.r.dir, "--pin", self.base, "--base", self.base]), glob)


@unittest.skipUnless(sys.version_info >= (3, 11), "REUSE.toml needs tomllib")
class NoBaseTest(unittest.TestCase):
    """--base none (DocumentServer): no history shared with upstream, so every file is ours."""

    def setUp(self):
        r = self.r = Repo()
        self.addCleanup(r.cleanup)
        r.git("update-index", "--add", "--cacheinfo", "160000,%s,core" % ("a" * 40))
        self.pin = r.commit("LICENSE", "AGPL + terms\n", "upstream licence, picked")
        for path, text in (("ours.sh", "#!/bin/sh\necho\n"), ("copied.sh", "#!/bin/sh\nupstream\n"),
                           ("ds.conf", "[program:x]\n"), ("nginx.conf", "worker 1;\n"),
                           ("headed.js", JS_94 + BODY), ("data.json", "{}\n")):
            r.commit(path, text, "add %s" % path)

    def gate(self, *extra):
        return quiet_main(["--repo", self.r.dir, "--pin", self.pin, "--base", "none", *extra])

    def test_ours_needs_the_pair_upstream_derived_our_block(self):
        r = self.r
        rep = check(r.dir, self.pin, own=True)
        self.assertEqual((["copied.sh", "ours.sh"], ["headed.js"]), (rep.missing_spdx, rep.missing_block))
        # Unchanged upstream (Ascensio alone) is left to REUSE.toml; aggregate = modified, our block in the file.
        r.commit("REUSE.toml", REUSE_HEAD + '\n[[annotations]]\npath = "nginx.conf"\nSPDX-FileCopyrightText = "Ascensio System SIA"\n'
                 'SPDX-License-Identifier = "AGPL-3.0-only"\n\n[[annotations]]\npath = ["copied.sh", "ds.*"]\n'
                 'SPDX-FileCopyrightText = ["Ascensio System SIA", "Euro-Office contributors"]\n'
                 'SPDX-License-Identifier = "AGPL-3.0-only"\nprecedence = "aggregate"\n', "annotate")
        rep = check(r.dir, self.pin, own=True)
        self.assertEqual((["ours.sh"], ["copied.sh", "ds.conf", "headed.js"]), (rep.missing_spdx, rep.missing_block))
        self.assertEqual(1, self.gate())
        self.assertEqual(1, self.gate("--stamp"))  # ds.conf: no comment style, so the stamp can't fix it
        r.git("checkout", "-q", "--", ".")
        # The stamp has no style for .conf: written by hand, like the supervisor programs.
        r.commit("ds.conf", "# %s\n# %s\n[program:x]\n" % tuple(OUR_BLOCK), "our block by hand")
        self.assertEqual(0, self.gate("--stamp"))
        r.git("commit", "-qam", "stamp")
        self.assertEqual(0, self.gate())
        self.assertIn("# " + OUR_BLOCK[1], r.git("show", "HEAD:copied.sh"))
        self.assertIn("# " + NEW_BLOCK[0], r.git("show", "HEAD:ours.sh"))

    def test_the_pair_on_a_derived_file_is_not_enough(self):
        r = self.r
        r.commit("copied.sh", "#!/bin/sh\n# %s\n# %s\nupstream\n" % tuple(NEW_BLOCK), "claimed as ours")
        r.commit("REUSE.toml", REUSE_HEAD + '\n[[annotations]]\npath = "copied.sh"\nSPDX-FileCopyrightText = "Ascensio System SIA"\n'
                 'precedence = "aggregate"\n', "annotate")
        self.assertIn("copied.sh", check(r.dir, self.pin, own=True).missing_block)

    def test_a_symlink_is_never_stamped(self):
        r = self.r
        os.symlink("ours.sh", os.path.join(r.dir, "link.sh"))
        r.git("add", "link.sh")
        r.git("commit", "-qm", "link")
        r.commit("REUSE.toml", REUSE_HEAD + '\n[[annotations]]\npath = ["copied.sh", "link.sh"]\n'
                 'SPDX-FileCopyrightText = "Ascensio System SIA"\nprecedence = "aggregate"\n', "annotate")
        self.assertNotIn("link.sh", check(r.dir, self.pin, own=True).missing_block)
        self.gate("--stamp")
        self.assertNotIn(OUR_BLOCK[1], r.git("show", ":ours.sh") + open(os.path.join(r.dir, "ours.sh")).read())

    def test_an_upstream_glob_naming_no_file_fails(self):
        r = self.r
        r.commit("REUSE.toml", REUSE_HEAD + '\n[[annotations]]\npath = "gone/*.sh"\nSPDX-FileCopyrightText = "Ascensio System SIA"\n'
                 'precedence = "aggregate"\n', "annotate")
        rep = check(r.dir, self.pin, own=True)
        self.assertEqual(["gone/*.sh"], rep.derived_unmatched)
        self.assertTrue(rep.failed(()))
        self.assertIn("::error file=REUSE.toml::", run_main(["--repo", r.dir, "--pin", self.pin, "--base", "none", "--github"]))

    def test_licence_file_still_compared_and_none_stands_alone(self):
        self.r.commit("LICENSE", "plain AGPL\n", "our licence")
        self.assertIn("LICENSE differs from the pin's", check(self.r.dir, self.pin, own=True).licence)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(2, self.gate("--base", self.pin))


class GitlinkTest(unittest.TestCase):
    def test_submodule_bump_of_ours_is_exempt(self):
        # DocumentServer, DesktopEditors: a gitlink names a commit the superproject doesn't have.
        r = Repo()
        self.addCleanup(r.cleanup)
        r.git("update-index", "--add", "--cacheinfo", "160000,%s,core" % ("a" * 40))
        base = build(r, {"a.js": JS_94 + BODY})
        r.git("update-index", "--cacheinfo", "160000,%s,core" % ("b" * 40))
        r.git("commit", "-q", "-m", "Update submodules")
        rep = check(r.dir, base, fork=[base])
        self.assertEqual(([], [], False), (rep.missing_block, rep.missing_spdx, rep.failed(())))


class StampPlacementTest(unittest.TestCase):
    def test_after_dockerfile_parser_directives(self):
        text = "# syntax=docker/dockerfile:1\n# escape=`\n# check=skip=all\nFROM scratch\n"
        self.assertEqual(text.replace("FROM", "# SPDX-License-Identifier: AGPL-3.0-only\n"
                                              "# SPDX-FileCopyrightText: Euro-Office contributors\n\nFROM"),
                         stamp_text("Dockerfile", text, NEW_BLOCK, "Ascensio"))

    def test_html_entry_page_templates(self):
        text = "<!DOCTYPE html>\n<html></html>\n"
        for name in ("index.html.deploy", "index.html.desktop"):
            self.assertEqual(text.replace("<html>", "<!--\n  SPDX-License-Identifier: AGPL-3.0-only\n"
                                                    "  SPDX-FileCopyrightText: Euro-Office contributors\n-->\n\n<html>"),
                             stamp_text(name, text, NEW_BLOCK, "Ascensio"))
        self.assertEqual(text, stamp_text("app.desktop", text, NEW_BLOCK, "Ascensio"))

    def test_xml_whatever_the_extension(self):
        text = '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE TS>\n<TS version="2.1">\n</TS>\n'
        self.assertEqual(text.replace("<TS ", "<!--\n  SPDX-FileCopyrightText: Euro-Office contributors\n"
                                              "  Modified by Euro-Office contributors, see MODIFICATIONS.txt\n-->\n\n<TS "),
                         stamp_text("langs/da.ts", text, OUR_BLOCK, "Ascensio"))
        self.assertEqual("<!--", comment_style("langs/da.ts", "\ufeff" + text, "Ascensio"))  # BOM
        self.assertIsNone(comment_style("logo.svg", '<?xml version="1.0"?>\n<svg/>\n', "Ascensio"))  # still exempt

    def test_line_ending_of_the_insertion_point(self):
        stray = JS_94 + BODY + "x();\r\n"
        self.assertNotIn("\r", stamp_text("a.js", stray, OUR_BLOCK, "Ascensio").replace("x();\r\n", ""))
        crlf = (JS_94 + BODY).replace("\n", "\r\n")
        self.assertNotIn("\n", stamp_text("a.js", crlf, OUR_BLOCK, "Ascensio").replace("\r\n", ""))


class YearInCopyrightTest(unittest.TestCase):
    def test_year_counts_as_the_notice(self):
        text = "// SPDX-License-Identifier: AGPL-3.0-only\n// SPDX-FileCopyrightText: 2026 Euro-Office contributors\nx;\n"
        self.assertEqual(text, stamp_text("n.js", text, NEW_BLOCK, "Ascensio"))
        r = Repo()
        self.addCleanup(r.cleanup)
        base = build(r, {"a.js": JS_94 + BODY})
        r.commit("n.js", text, "new, with a year")
        self.assertEqual([], check(r.dir, base, fork=[base]).missing_spdx)


PILOT = os.environ.get("MODRECORD_SDKJS_PILOT", "")  # the sdkjs 9.4 merge pilot worktree


@unittest.skipUnless(PILOT and os.path.isdir(PILOT), "set MODRECORD_SDKJS_PILOT to the sdkjs merge pilot worktree")
class SdkjsPilotTest(unittest.TestCase):
    def test_pilot_results(self):
        rep = check(PILOT, "72b0421c0bbf9d01eed9cf14834ae47eb2df1b50")
        self.assertEqual([], rep.not_preserved)
        self.assertEqual(["tests/runAll.js"], rep.ours["Pursuant to Section 7(b)"])
        self.assertEqual(["common/bidi/generate-types.py", "tools/update_color_schemes.py"],
                         rep.upstream["Pursuant to Section 7(b)"])
        self.assertEqual(["tests/runAll.js"], rep.ours["Pursuant to Section 7(e)"])
        self.assertEqual([], rep.licence)


if __name__ == "__main__":
    unittest.main()
