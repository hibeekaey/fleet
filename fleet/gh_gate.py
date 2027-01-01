"""fleet-gh: the `gh` a lane session finds first on its PATH. It merges a pull request only when every check passed.

install.sh links it as `gh` in the lane bin folder, which the watcher puts first on each lane's PATH, so it also covers
the scripts and subagents a lane runs. `gh pr merge` goes through only when, on the PR's head commit, the latest run of
every workflow is finished and passed (a queued workflow has no checks to show yet) and every reported check passed. The
merge is then pinned to that commit. Anything it cannot read refuses the merge. A merge through `gh api` is refused, and so
is every other write to main or master: a ref update, a file written to it, a rename, a fork's sync. A write whose branch
the command line does not show counts as one to main. Every other command is handed to the real gh unchanged.

Not covered: another client than gh, a mutation read from a file, a gh extension, a default branch with another name, and
an interactive shell (bash -i) whose profile puts another gh first."""

import json
import os
import posixpath
import re
import subprocess
import sys
import urllib.parse

VALUE_SHORT = "AbFtR"
VALUE_LONG = (
    "--author-email",
    "--body",
    "--body-file",
    "--match-head-commit",
    "--subject",
    "--repo",
    "--branch",
    "--source",
)
PASSED = ("success", "neutral", "skipped")
API_SHORT = {"X": "method", "H": "header", "f": "field", "F": "field", "q": "jq", "t": "template", "p": "preview"}
API_LONG = {"raw-field": "field", "input": "input", "cache": "cache", "hostname": "hostname"}
API_LONG.update({name: name for name in API_SHORT.values()})
MAIN = ("main", "master")
REF_MUTATION = re.compile(r"\b(updateRefs?|createRef|deleteRef|createCommitOnBranch|mergeBranch)\b")
COMMANDS = """agent-task alias api attestation auth browse cache co codespace completion config copilot extension gist
    gpg-key help issue label licenses org pr preview project release repo ruleset run search secret skill ssh-key status
    variable version workflow""".split()


class Refuse(Exception):
    pass


class RefuseWrite(Refuse):
    """A write to main that is not a merge: waiting for checks does not help."""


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
            if name in VALUE_LONG or value.lower() not in ("false", "f", "0"):
                flags[name] = value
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
    """True when a `gh api` command line would merge a pull request or a branch."""
    text = " ".join(argv)
    if "mergePullRequest" in text or "enablePullRequestAutoMerge" in text:
        return True
    paths = [a.split("?")[0].rstrip("/") for a in argv]
    put = re.search(r"(?:^|\s)(?:-[a-z]*X|--method)[\s=]*PUT(?:\s|$)", text, re.I)
    return any(
        re.fullmatch(r"/?repos/[^/]+/[^/]+/merges", p) or (put and "/pulls/" in p and p.endswith("/merge"))
        for p in paths
    )


def parse_api(argv):
    """(path, method, {field: value}, whether the body comes from a file) of a `gh api` command line."""
    path, method, fields, body, rest = "", "", {}, False, list(argv)
    while rest:
        a, name, value = rest.pop(0), None, None
        if a.startswith("--"):
            long, eq, v = a[2:].partition("=")
            name, value = API_LONG.get(long), v if eq else None
        elif a.startswith("-") and len(a) > 1:
            for n, c in enumerate(a[1:], 2):
                if c in API_SHORT:
                    name, value = API_SHORT[c], a[n:].removeprefix("=") or None
                    break
        elif not path:
            path = a
        if name and value is None:
            value = rest.pop(0) if rest else ""
        if name == "method":
            method = value.upper()
        elif name == "field":
            key, _, v = value.partition("=")
            fields[key] = v
        elif name == "input":
            body = True
    return path, method or ("POST" if fields or body else "GET"), fields, body


def main_write(argv):
    """What a `gh api` command line would do to main, or None."""
    path, method, fields, body = parse_api(argv)
    if path.strip("/") == "graphql":
        found = REF_MUTATION.search(" ".join(argv))
        return "the mutation %s writes a branch" % found[1] if found else None
    if method == "GET":
        return None
    path, _, query = re.sub(r"^https?://[^/]+/(api/v3/)?", "", path).partition("?")
    path = posixpath.normpath("/" + urllib.parse.unquote(path).strip("/")).replace("//", "/")
    fields = {**dict(urllib.parse.parse_qsl(query)), **fields}
    route = re.fullmatch(r"/repos/[^/]+/[^/]+/(.+)", path, re.I)
    if not route:
        return None
    route = route[1]

    def hits(branch):
        """A branch that is main, or that the command line does not show (@file, {branch}, in the body)."""
        branch = (branch or "").removeprefix("refs/heads/").removeprefix("heads/")
        return branch in MAIN or not branch or branch[0] in "@{"

    if re.match(r"contents(/|$)", route, re.I):
        return (
            "it writes a file to %s" % (fields.get("branch") or "the default branch")
            if hits(fields.get("branch"))
            else None
        )
    ref = re.fullmatch(r"git/refs/heads/(.+)", route, re.I)
    if ref and hits(ref[1]):
        return "it moves or deletes %s" % ref[1]
    if re.fullmatch(r"git/refs", route, re.I) and not fields.get("ref", "").startswith("refs/tags/"):
        return "it creates %s" % (fields.get("ref") or "a ref it does not name") if hits(fields.get("ref")) else None
    if re.fullmatch(r"merge-upstream", route, re.I) and hits(fields.get("branch")):
        return "it brings a fork's main up to date"
    rename = re.fullmatch(r"branches/(.+)/rename", route, re.I)
    if rename and (hits(rename[1]) or hits(fields.get("new_name"))):
        return "it renames %s" % rename[1]
    return None


def alias(gh, word):
    """What the user's own gh command `word` stands for, or nothing."""
    if word in COMMANDS or word.startswith("-"):
        return ""
    for line in ask(gh, "alias", "list", ok=(0, 1)).splitlines():
        name, _, text = line.partition(":")
        if name.strip() == word:
            return text.strip()
    return ""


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
        # a run that skipped every job says nothing about the commit, so it never replaces one that ran
        rank = (run["conclusion"] != "skipped", run["id"])
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, run)
    bad = []
    for _, run in latest.values():
        state = run["conclusion"] if run["status"] == "completed" else run["status"]
        if state not in PASSED:
            bad.append("workflow %s: %s" % (run["name"], state))
    rollup = read(gh, "pr", "view", str(number), "--repo", repo, "--json", "statusCheckRollup")["statusCheckRollup"]
    if rollup:
        checks = read(gh, "pr", "checks", str(number), "--repo", repo, "--json", "name,bucket", ok=(0, 1, 8))
        bad += ["check %s: %s" % (c["name"], c["bucket"]) for c in checks if c["bucket"] not in ("pass", "skipping")]
    elif not latest and read(gh, "api", "repos/%s/actions/workflows" % repo)["total_count"]:
        bad.append("no check has started on this commit; if none ever will, the coordinator merges it")
    return bad


def gate(gh, argv):
    """The arguments to run gh with. Raises Refuse when this would merge a PR whose checks have not all passed."""
    if argv[:1] == ["api"]:
        if api_merge(argv):
            raise Refuse("merge with `gh pr merge`, which reads the checks first")
        what = main_write(argv[1:])
        if what:
            raise RefuseWrite(what)
    hidden = alias(gh, argv[0]) if argv else ""
    if re.search(r"\b(merge|api|sync)\b", hidden):
        raise Refuse("the alias `%s` hides `%s`: write the command out" % (argv[0], hidden))
    pos, flags = parse(argv)
    if pos[:2] == ["repo", "sync"] and len(pos) > 2 and not {"--help", "-h"} & set(flags):
        raise RefuseWrite("it brings a fork's branch up to date on GitHub")
    if pos[:2] != ["pr", "merge"] or {"--help", "-h", "--disable-auto"} & set(flags):
        return argv
    where = ["--repo", flags["--repo"]] if flags.get("--repo") else []
    pr = read(gh, "pr", "view", *pos[2:3], *where, "--json", "number,headRefOid,url")
    repo, head = "/".join(pr["url"].split("/")[3:5]), pr["headRefOid"]
    want = flags.get("--match-head-commit")
    if want == "":
        raise Refuse("--match-head-commit is empty")
    if want and want != head:
        raise Refuse("its head is %s, not the %s you checked" % (head, want))
    bad = not_passed(gh, repo, pr["number"], head)
    if bad:
        raise Refuse("on %s#%s at %s:\n  %s" % (repo, pr["number"], head[:12], "\n  ".join(bad)))
    if want:
        return argv
    at = argv.index("merge", argv.index("pr")) + 1
    return [*argv[:at], "--match-head-commit", head, *argv[at:]]


def main():
    argv = sys.argv[1:]
    try:
        gh = real_gh()
        try:
            argv = gate(gh, argv)
        except (KeyError, TypeError, AttributeError) as e:
            raise Refuse("could not read the checks: unexpected answer from gh (%r)" % e) from e
    except RefuseWrite as e:
        print(
            "fleet: nothing was written, %s\nmain changes only through a pull request merged with `gh pr merge`. Name "
            "another branch on the command line, or ask the coordinator with `fleet-ledger ask`." % e,
            file=sys.stderr,
        )
        sys.exit(1)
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
