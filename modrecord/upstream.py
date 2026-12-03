"""Check the configured baselines against upstream history itself.

The record must start at the LAST merged upstream commit. Starting at the original fork point
lists Ascensio's own commits as ours, and that failure looks exactly like success.
"""
from .collect import RecordError, rev_globs


def verify_baselines(git, cfg, ref, globs):
    exclude = rev_globs(globs) + ([cfg.history_before] if cfg.history_before else [])
    boundary = [line[1:] for line in git.run("rev-list", "--boundary", ref, "--not", *exclude).splitlines()
                if line.startswith("-")]
    if not boundary:
        raise RecordError("no upstream commit from %s is reachable from %s" % (" ".join(globs), ref))
    derived = set(git.run("merge-base", "--independent", *boundary).split()) - set(exclude)
    configured = {git.run("rev-parse", b + "^{commit}").strip() for b in cfg.baselines}
    if derived != configured:
        raise RecordError("configured baselines %s differ from the last merged upstream commits %s"
                          % (sorted(configured), sorted(derived)))
    ours = int(git.run("rev-list", "--count", ref, "--not", *exclude))
    ahead = int(git.run("rev-list", "--count", ref, "--not", *cfg.baselines,
                        *([cfg.history_before] if cfg.history_before else [])))
    if ours != ahead:
        raise RecordError("%d commits are ahead of the baselines but %d are absent from upstream"
                          % (ahead, ours))
