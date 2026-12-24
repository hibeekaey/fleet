"""fleet-gh: the `gh` a lane session finds first on its PATH. It merges a pull request only when every check passed.

install.sh links it as `gh` in the lane bin folder, which the watcher puts first on each lane's PATH, so it also covers
the scripts and subagents a lane runs. `gh pr merge` goes through only when, on the PR's head commit, the latest run of
every workflow is finished and passed (a queued workflow has no checks to show yet) and every reported check passed. The
merge is then pinned to that commit. Anything it cannot read refuses the merge. A merge through `gh api` is refused.
Every other command is handed to the real gh unchanged.

Not covered: another client than gh, and a merge mutation read from a file."""

import json
import os
import subprocess
import sys

VALUE_SHORT = "AbFtR"
VALUE_LONG = ("--author-email", "--body", "--body-file", "--match-head-commit", "--subject", "--repo")
PASSED = ("success", "neutral", "skipped")


class Refuse(Exception):
    pass


def real_gh(path=None, own=None):
    """The first gh on PATH that is not this program."""
    own = os.path.realpath(own or sys.argv[0])
    for d in (os.environ.get("PATH", "") if path is None else path).split(os.pathsep):
        p = os.path.join(d or ".", "gh")
        if os.access(p, os.X_OK) and not os.path.isdir(p) and os.path.realpath(p) != own:
            return p
    sys.exit("fleet: the real gh is not on PATH")


def parse(argv):
    """(positionals, {flag: value}) of a `gh pr` command line, with its short flags split the way gh reads them."""
    pos, flags, i = [], {}, 0
    while i < len(argv):
        a = argv[i]
        i += 1
        if a == "--":
            pos += argv[i:]
            break
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if name in VALUE_LONG and not eq:
                value = argv[i] if i < len(argv) else ""
                i += 1
            flags[name] = value if name in VALUE_LONG or eq else "true"
        elif a.startswith("-") and len(a) > 1:
            for n, c in enumerate(a[1:], 2):
                if c in VALUE_SHORT:
                    value = a[n:]
                    if not value:
                        value = argv[i] if i < len(argv) else ""
                        i += 1
                    flags["--repo" if c == "R" else "-" + c] = value.removeprefix("=")
                    break
                flags["-" + c] = "true"
        else:
            pos.append(a)
    return pos, flags


def api_merge(argv):
    """True when a `gh api` command line would merge a pull request."""
    text = " ".join(argv)
    if "mergePullRequest" in text or "enablePullRequestAutoMerge" in text:
        return True
    put = any(
        a.upper() in ("-XPUT", "-X=PUT", "--METHOD=PUT")
        or (a in ("-X", "--method") and argv[n + 1 : n + 2] and argv[n + 1].upper() == "PUT")
        for n, a in enumerate(argv)
    )
    return put and any("/pulls/" in a and a.split("?")[0].rstrip("/").endswith("/merge") for a in argv)


def ask(gh, *args, ok=(0,)):
    try:
        r = subprocess.run([gh, *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refuse("could not read the checks: %s" % e) from e
    if r.returncode not in ok:
        raise Refuse("could not read the checks: %s" % (r.stderr.strip().splitlines() or ["gh failed"])[0])
    return r.stdout


def read(gh, *args, ok=(0,)):
    try:
        return json.loads(ask(gh, *args, ok=ok))
    except ValueError as e:
        raise Refuse("could not read the checks: gh gave no JSON") from e


def not_passed(gh, repo, number, head):
    """One line per workflow run or check on head that has not passed."""
    pages = read(gh, "api", "--paginate", "--slurp", "repos/%s/actions/runs?head_sha=%s&per_page=100" % (repo, head))
    latest = {}
    for run in (r for page in pages for r in page["workflow_runs"]):
        key = (run["workflow_id"], run["event"])
        if key not in latest or run["id"] > latest[key]["id"]:
            latest[key] = run
    bad = []
    for run in latest.values():
        state = run["conclusion"] if run["status"] == "completed" else run["status"]
        if state not in PASSED:
            bad.append("workflow %s: %s" % (run["name"], state))
    rollup = read(gh, "pr", "view", str(number), "--repo", repo, "--json", "statusCheckRollup")["statusCheckRollup"]
    if rollup:
        checks = read(gh, "pr", "checks", str(number), "--repo", repo, "--json", "name,bucket", ok=(0, 1, 8))
        bad += ["check %s: %s" % (c["name"], c["bucket"]) for c in checks if c["bucket"] not in ("pass", "skipping")]
    elif not latest and read(gh, "api", "repos/%s/actions/workflows" % repo)["total_count"]:
        bad.append("no check has started on this commit")
    return bad


def gate(gh, argv):
    """The arguments to run gh with. Raises Refuse when this would merge a PR whose checks have not all passed."""
    if argv[:1] == ["api"] and api_merge(argv):
        raise Refuse("merge with `gh pr merge`, which reads the checks first")
    pos, flags = parse(argv)
    if pos[:2] != ["pr", "merge"] or {"--help", "-h", "--disable-auto"} & set(flags):
        return argv
    where = ["--repo", flags["--repo"]] if flags.get("--repo") else []
    pr = read(gh, "pr", "view", *pos[2:3], *where, "--json", "number,headRefOid,url")
    repo, head = "/".join(pr["url"].split("/")[3:5]), pr["headRefOid"]
    want = flags.get("--match-head-commit")
    if want and want != head:
        raise Refuse("its head is %s, not the %s you checked" % (head, want))
    bad = not_passed(gh, repo, pr["number"], head)
    if bad:
        raise Refuse("on %s#%s at %s:\n  %s" % (repo, pr["number"], head[:12], "\n  ".join(bad)))
    return argv if want else [*argv, "--match-head-commit", head]


def main():
    argv = sys.argv[1:]
    try:
        gh = real_gh()
        try:
            argv = gate(gh, argv)
        except (KeyError, TypeError, AttributeError) as e:
            raise Refuse("could not read the checks: unexpected answer from gh (%r)" % e) from e
    except Refuse as e:
        print(
            "fleet: not merged, %s\nWait until every check has passed, then merge again. Only the coordinator may merge "
            "without them: ask with `fleet-ledger ask`." % e,
            file=sys.stderr,
        )
        sys.exit(1)
    sys.stdout.flush()
    os.execv(gh, [gh, *argv])


if __name__ == "__main__":
    main()
