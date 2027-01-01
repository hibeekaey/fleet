"""In a lane, gh merges a pull request only when every check on its head has finished and passed."""

import json
import os
import subprocess
import sys

import pytest
from conftest import SRC

from fleet import config

HEAD = "a" * 40
FAKE = """#!%s
import json, os, sys
a = sys.argv[1:]
d = json.load(open(os.environ["FAKE"]))
if a[:2] == ["pr", "view"]:
    print(json.dumps({"number": 7, "headRefOid": "%s", "url": "https://github.com/o/r/pull/7", "statusCheckRollup": d["checks"]}))
elif a[:2] == ["pr", "checks"]:
    print(json.dumps(d["checks"])); sys.exit(8)
elif a[0] == "api" and "actions/runs" in a[-1]:
    if d["runs"] is None: sys.exit("HTTP 502")
    print(json.dumps([{"workflow_runs": d["runs"]}]))
elif a[:2] == ["alias", "list"]:
    print("land: pr merge --squash\\nmine: pr list --author @me\\npr land: pr merge --squash\\nl2: land\\ndo: pr $1 7")
elif a[0] == "api" and a[-1].endswith("actions/workflows"):
    print(json.dumps({"total_count": d.get("workflows", 1)}))
else:
    print("RAN " + " ".join(a))
"""


def wf(status, conclusion=None, id=1, workflow=1):
    return dict(id=id, workflow_id=workflow, event="pull_request", name="CI", status=status, conclusion=conclusion)


OK = dict(runs=[wf("completed", "success")], checks=[dict(name="test", bucket="pass")])


@pytest.fixture
def gh(tmp_path):
    lane_bin, real = tmp_path / "lane-bin", tmp_path / "real"
    for d in (lane_bin, real):
        d.mkdir()
    (real / "gh").write_text(FAKE % (sys.executable, HEAD))
    (lane_bin / "fleet-gh").write_text("#!%s\nfrom fleet.gh_gate import main\nmain()\n" % sys.executable)
    (lane_bin / "gh").symlink_to(lane_bin / "fleet-gh")
    for f in (real / "gh", lane_bin / "fleet-gh"):
        f.chmod(0o755)
    env = dict(os.environ, PYTHONPATH=SRC, FAKE=str(tmp_path / "fake.json"))
    env["PATH"] = "%s:%s:%s" % (lane_bin, real, env["PATH"])

    def go(state, command):
        (tmp_path / "fake.json").write_text(json.dumps(state))
        return subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True)

    return go


def test_a_merge_with_every_check_passed_is_pinned_to_the_commit_that_was_read(gh):
    r = gh(OK, "gh pr merge 7 -R o/r --squash --admin")
    assert r.stdout == "RAN pr merge --match-head-commit %s 7 -R o/r --squash --admin\n" % HEAD, r.stderr
    rerun = dict(OK, runs=[wf("completed", "failure", id=1), wf("completed", "success", id=2)])
    assert gh(rerun, "gh pr merge 7 -R o/r --squash").returncode == 0, "only the latest run of a workflow counts"


@pytest.mark.parametrize(
    "state, why",
    [
        (dict(OK, checks=[dict(name="preview (x)", bucket="pending")]), "check preview (x): pending"),
        (dict(OK, checks=[dict(name="outside", bucket="fail")]), "check outside: fail"),
        (dict(OK, runs=[*OK["runs"], wf("queued", id=2, workflow=2)]), "workflow CI: queued"),
        (dict(OK, runs=[wf("completed", "startup_failure")]), "workflow CI: startup_failure"),
        (dict(OK, runs=[wf("completed", "cancelled")]), "workflow CI: cancelled"),
        (dict(OK, runs=[wf("completed", "failure", id=1), wf("completed", "skipped", id=2)]), "workflow CI: failure"),
        (dict(runs=[], checks=[]), "no check has started"),
        (dict(OK, runs=None), "could not read the checks"),
    ],
)
def test_a_merge_is_refused(gh, state, why):
    for command in (
        "gh pr merge 7 -R o/r --squash --admin",
        "gh pr -Ro/r merge --auto -sd 7 && echo merged",
        "gh -R o/r pr merge 7",
        "gh --squash pr merge 7",
        "gh --unknown x pr merge 7",
        "gh pr merge --disable-auto=false --squash -- 7",
    ):
        r = gh(state, command)
        assert r.returncode == 1 and "merged" not in r.stdout and "RAN" not in r.stdout
        assert why in r.stderr


def test_a_head_that_moved_and_a_merge_through_the_api_are_refused(gh):
    assert "its head is" in gh(OK, "gh pr merge 7 -R o/r --match-head-commit %s" % ("b" * 40)).stderr
    assert "is empty" in gh(OK, 'gh pr merge 7 -R o/r --match-head-commit "$unset"').stderr
    for command in (
        "gh api -X PUT repos/o/r/pulls/7/merge",
        "gh api --method=put /repos/o/r/pulls/7/merge -f merge_method=squash",
        "gh api -iXPUT repos/o/r/pulls/7/merge",
        "gh api repos/o/r/merges -f base=main -f head=x",
        "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'",
    ):
        assert "RAN" not in gh(OK, command).stdout


@pytest.mark.parametrize(
    "command",
    [
        "api -X PATCH repos/o/r/git/refs/heads/main -f sha=x",
        "api --method=DELETE /repos/o/r/git/refs/heads/master",
        "api repos/o/r/git/refs/heads/main -F force=true -f sha=x",
        "api -XPATCH https://api.github.com/repos/o/r/git/refs/heads%2Fmain --input body.json",
        "api -X PATCH repos/o/r//git/refs/x/../heads/main",
        "api -X PATCH 'repos/{owner}/{repo}/git/refs/heads/{branch}' -f sha=x",
        "api repos/o/r/git/refs -f ref=refs/heads/main -f sha=x",
        "api repos/o/r/git/refs --input body.json",
        "api -X PUT repos/o/r/contents/a.txt -f message=m -f content=x",
        "api -X PUT repos/o/r/contents/a.txt -f message=m -f branch=main",
        "api -X PUT repos/o/r/contents/a.txt -F branch=@name",
        "api -iX DELETE 'repos/o/r/contents/a.txt?branch=refs/heads/main' -f sha=x",
        "api repos/o/r/branches/main/rename -f new_name=old",
        "api repos/o/r/branches/x/rename -f new_name=main",
        "api repos/o/r/merge-upstream -f branch=main",
        "api graphql -f query='mutation { updateRef(input: {}) { clientMutationId } }'",
        "api graphql -f query='mutation { createCommitOnBranch(input: {}) { clientMutationId } }'",
        "api -X PATCH repositories/123/git/refs/heads/main -f sha=x",
        "api -X PUT repositories/123/contents/a.txt -f message=m",
        "api -X PATCH 'repos/o/r/git/refs/heads/main#x' -f sha=x",
        "api -X PUT 'repos/o/r/pulls/7/merge#x'",
        "api 'repos/o/r/merges#x' -f base=main -f head=x",
        "api -X PATCH HTTPS://API.github.com/repos/o/r/git/refs/heads/main -f sha=x",
        "api -X PATCH repos/:owner/:repo/git/refs/heads/:branch -f sha=x",
        "api -X PUT repos/o/r/contents/a.txt -F branch=:branch",
        "api -X PUT repos/o/r/contents/a.txt --input body.json -f branch=fix",
        "api repos/o/r/git/refs --input body.json -f ref=refs/heads/fix",
        "api https://api.github.com/graphql -f query='mutation { updateRef(input: {}) { clientMutationId } }'",
        "api 'graphql?x=1' -f query='mutation { updateRef(input: {}) { clientMutationId } }'",
        "api graphql -f query='mutation { enqueuePullRequest(input: {}) { clientMutationId } }'",
        "api -X PUT repos/o/r/pulls/7/%6Derge",
        "api -H 'X-HTTP-Method-Override: DELETE' repos/o/r/git/refs/heads/main",
        "api --unknown x -X PATCH repos/o/r/git/refs/heads/main -f sha=x",
        "api -X PUT repos/o/r/contents/a.txt -f branch=fix -f branch=main",
        "-X PATCH api repos/o/r/git/refs/heads/main -f sha=x",
        "-XPUT api repos/o/r/pulls/7/merge",
        "--jq .ref api -X PATCH repos/o/r/git/refs/heads/main -f sha=x",
        "-f sha=x api -X PATCH repos/o/r/git/refs/heads/main",
        "--unknown x land 7",
        "--unknown x repo sync o/r",
        "repo sync o/r",
        "land 7",
        "pr land 7",
        "pr -R o/r land 7",
        "l2 7",
        "do merge",
    ],
)
def test_a_write_to_main_that_is_no_gated_merge_is_refused(gh, command):
    r = gh(OK, "gh " + command)
    assert r.returncode == 1 and "RAN" not in r.stdout
    assert "fleet: not" in r.stderr and "Traceback" not in r.stderr


def test_everything_else_reaches_the_real_gh(gh):
    broken = dict(OK, runs=None)
    for command in (
        "pr list",
        "pr merge --help",
        "api repos/o/r/pulls/7/merge",
        "api repos/o/r/contents/merges",
        "pr comment 7 --body merge",
        "api repos/o/r/git/refs/heads/main",
        "api repos/o/r/contents/a.txt?ref=main",
        "api -X PATCH repos/o/r/git/refs/heads/fix/main -f sha=x",
        "api -X DELETE repos/o/r/git/refs/heads/main-2",
        "api repos/o/r/git/refs -f ref=refs/heads/fix -f sha=x",
        "api repos/o/r/git/refs -f ref=refs/tags/v1 -f sha=x",
        "api -X PUT repos/o/r/contents/a.txt -f message=main -f branch=fix",
        "api -X POST repos/o/r/actions/jobs/1/rerun",
        "api -X POST repos/o/r/dispatches -f event_type=main",
        "api -X PATCH repos/o/r/issues/1 -f title=main",
        "repo sync --branch main",
        "release create v1 --target main",
        "mine",
        "--version",
        "--jq .ref api repos/o/r/git/refs/heads/main",
        "-R o/r pr view 8 --web",
    ):
        assert gh(broken, "gh " + command).stdout == "RAN %s\n" % command
    assert gh(dict(runs=[], checks=[], workflows=0), "gh pr merge 7").returncode == 0, "a repo with no workflows"


def test_a_lane_finds_the_gate_before_the_real_gh(env):
    c = config.load()
    assert config.lane_path(c, "/usr/bin") == "/usr/bin"
    os.makedirs(config.lane_bin())
    os.symlink("/bin/true", os.path.join(config.lane_bin(), "gh"))
    assert config.lane_path(c, "/usr/bin").split(":")[0] == config.lane_bin()
