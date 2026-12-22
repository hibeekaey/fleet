"""A lane whose start keeps failing is not left failing silently (lane-dependabot, 22 Dec 2026: a .started marker with
no Claude conversation behind it made every `claude --continue` exit at once, 652 times, and nobody was told)."""

import os
import re
import subprocess
import time

from conftest import run


def sessions(e):
    r = subprocess.run(
        ["tmux", "-L", e["_sock"], "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True
    )
    return r.stdout.split()


def fake_claude(e, give_up_after=0):
    """A stand-in for claude: --continue with no conversation in its folder gives up (after give_up_after seconds) and
    exits, as claude does; any other start makes the conversation and runs."""
    d = os.path.join(e["_tmp"], "fakebin-%s" % give_up_after)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "claude")
    with open(p, "w") as f:
        f.write(
            "#!/bin/sh\n"
            'for a in "$@"; do\n'
            '  if [ "$a" = --continue ] && [ ! -f .conversation ]; then\n'
            "    sleep %s\n"
            '    echo "No conversation found to continue" >&2; exit 1\n'
            "  fi\n"
            "done\n"
            "touch .conversation\n"
            "exec sleep 600\n" % give_up_after
        )
    os.chmod(p, 0o755)
    return p


def lane_with_marker(e):
    """Lane a, which ran once (its .started marker is there) but whose conversation is gone: the 22 Dec state."""
    run(e, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(e, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    wd = os.path.join(e["_tmp"], "lanes", "a")
    os.makedirs(wd)
    marker = os.path.join(wd, ".started")
    with open(marker, "w") as f:
        f.write("2026-12-22T08:06:00Z")
    return wd, marker


def start_messages(e):
    d = os.path.join(e["_tmp"], "store", "ledger", "messages")
    out = []
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        with open(os.path.join(d, name)) as f:
            text = f.read()
        if '"kind": "start"' in text:
            out.append(text)
    return out


def test_a_resume_with_no_conversation_starts_fresh_on_the_next_try(env):
    wd, marker = lane_with_marker(env)
    e = dict(env, FLEET_LANE_CMD=fake_claude(env))
    r = run(e, "lane_watch", "--once")
    assert r.returncode == 1 and "no conversation to continue; the next start is fresh" in r.stderr, r.stderr
    assert sessions(env) == [] and not os.path.exists(marker)
    time.sleep(3.2)  # FLEET_LANE_RETRY_S
    r = run(e, "lane_watch", "--once")
    assert r.returncode == 0, r.stderr
    assert sessions(env) == ["lane-a"]
    assert os.path.exists(marker) and os.path.exists(os.path.join(wd, ".conversation"))


def test_a_resume_that_gives_up_after_the_start_check_is_still_a_failed_start(env):
    # claude can take longer than the watcher's one-second check to give up on a resume (a loaded host).
    wd, marker = lane_with_marker(env)
    e = dict(env, FLEET_LANE_CMD=fake_claude(env, give_up_after=1.5))
    r = run(e, "lane_watch", "--once")
    assert r.returncode == 0 and "started lane-a" in r.stdout, (r.stdout, r.stderr)
    time.sleep(1.0)
    assert sessions(env) == []
    r = run(e, "lane_watch", "--once")
    assert r.returncode == 1 and "ended before the next pass" in r.stderr and "the next start is fresh" in r.stderr
    assert not os.path.exists(marker)
    time.sleep(3.2)
    assert run(e, "lane_watch", "--once").returncode == 0
    assert sessions(env) == ["lane-a"] and os.path.exists(os.path.join(wd, ".conversation"))


def test_a_failed_resume_keeps_a_conversation_that_exists(env):
    # Claude Code keeps the folder's conversations in ~/.claude/projects/<folder, non-alphanumerics as ->.
    wd, marker = lane_with_marker(env)
    project = os.path.join(env["HOME"], ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", wd))
    os.makedirs(project)
    open(os.path.join(project, "c0ffee.jsonl"), "w").close()
    r = run(dict(env, FLEET_LANE_CMD=fake_claude(env)), "lane_watch", "--once")
    assert r.returncode == 1 and "its conversation is kept" in r.stderr, r.stderr
    assert os.path.exists(marker)


def test_three_failed_starts_in_a_row_tell_the_coordinators_once_until_the_lane_starts(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    failing = dict(env, FLEET_LANE_CMD="false", FLEET_LANE_RETRY_S="0.3")

    def tries(e, k):
        for _ in range(k):
            time.sleep(0.35)
            run(e, "lane_watch", "--once")

    tries(failing, 2)
    assert start_messages(env) == [], "two failures are not yet reported"
    tries(failing, 1)
    (m,) = start_messages(env)
    assert '"from_lane": "a"' in m and "failed to start 3 times in a row" in m and "exited at once" in m
    tries(failing, 3)
    assert len(start_messages(env)) == 1, "a lane that keeps failing is reported once"
    # It starts and a later pass sees it running: the count starts again, and a new run of failures is reported again.
    tries(dict(env, FLEET_LANE_RETRY_S="0.3"), 2)
    assert sessions(env) == ["lane-a"]
    subprocess.run(["tmux", "-L", env["_sock"], "kill-session", "-t", "=lane-a"])
    tries(failing, 3)
    assert len(start_messages(env)) == 2
