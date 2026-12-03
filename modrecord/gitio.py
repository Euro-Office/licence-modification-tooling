"""The one place that runs git. Everything else takes a Git and can be tested against a fake."""
import os
import subprocess


PINNED = ["-c", "core.quotePath=false", "-c", "diff.renames=true", "-c", "diff.renameLimit=0",
          "-c", "log.showSignature=false", "-c", "i18n.logOutputEncoding=UTF-8", "-c", "color.ui=never"]


class GitError(RuntimeError):
    pass


class Git:
    def __init__(self, repo):
        self.repo = repo
        # The output must not depend on whoever runs it: no locale, no system or global config.
        self._env = dict(os.environ, LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    def _call(self, args, input=None):
        # -c overrides the repository's own config for everything that shapes the output.
        return subprocess.run(["git", "-C", self.repo, *PINNED, *args], env=self._env, input=input,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def call(self, *args, input=None):
        """Run git and return the CompletedProcess; the caller judges the exit code."""
        return self._call(args, input)

    def run(self, *args, input=None):
        proc = self._call(args, input)
        if proc.returncode != 0:
            raise GitError("git %s: %s" % (" ".join(args), proc.stderr.decode(errors="replace").strip()))
        return proc.stdout.decode()

    def is_ancestor(self, a, b):
        proc = self._call(["merge-base", "--is-ancestor", a, b])
        if proc.returncode not in (0, 1):
            raise GitError("merge-base --is-ancestor %s %s: %s" % (a, b, proc.stderr.decode().strip()))
        return proc.returncode == 0
