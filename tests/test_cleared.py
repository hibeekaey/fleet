"""A cleared lane's session ends on its own; a place that brings no new items does not wake a finished lane."""

import subprocess
import time
from types import SimpleNamespace

from conftest import run
from test_restart import lane, sessions


def placed(env, *extra):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    assert run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y", *extra).returncode == 0


def watcher():
    from fleet import config, lane_watch

    cfg = config.load()
    return lane_watch.Watcher(cfg, lane_watch.open_store(cfg))


def test_cleared_lane_session_ends_within_a_pass(env):
    placed(env)
    assert run(env, "lane_watch", "--once").returncode == 0
    assert "lane-a" in sessions(env) and lane(env, "a")["state"] == "running"
    run(env, "ledger", "item", "a", "x", "--status", "done")
    run(env, "ledger", "set", "a", "--state", "cleared")
    assert run(env, "lane_watch", "--once").returncode == 0
    assert "lane-a" not in sessions(env), "a cleared lane's session is ended"
    rec = lane(env, "a")
    assert rec["state"] == "cleared" and rec["session"] == ""
    assert run(env, "lane_watch", "--once").returncode == 0
    assert "lane-a" not in sessions(env) and lane(env, "a")["state"] == "cleared", "and not started again"


def test_cleared_lane_with_open_items_is_ended_too(env):
    placed(env)
    assert run(env, "lane_watch", "--once").returncode == 0
    run(env, "ledger", "set", "a", "--state", "cleared")
    assert run(env, "lane_watch", "--once").returncode == 0
    assert "lane-a" not in sessions(env) and lane(env, "a")["state"] == "cleared"


def test_owed_enter_is_sent_before_the_session_ends(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    w = watcher()
    w.seen.add("k")
    w.pending["a"] = {"key": "k", "session": "$1 7"}
    calls = []

    def tm(*a, **k):
        calls.append(a)
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout="$1 7", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    w.tm = tm
    w.stage()
    keys = [c[0] if c[0] != "send-keys" else c[-1] for c in calls if c[0] in ("send-keys", "kill-session")]
    assert keys == ["Enter", "kill-session"], "the owed Enter goes first, then the session ends"
    assert "a" not in w.pending and lane(env, "a")["state"] == "cleared"


def test_failed_owed_enter_keeps_the_session_for_the_next_pass(env):
    import pytest

    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    w = watcher()
    w.seen.add("k")
    w.pending["a"] = {"key": "k", "session": "$1 7"}
    calls = []

    def tm(*a, **k):
        calls.append(a)
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout="$1 7", stderr="")
        return SimpleNamespace(returncode=1 if a[0] == "send-keys" else 0, stdout="", stderr="")

    w.tm = tm
    with pytest.raises(RuntimeError):
        w.stage()
    assert not any(c[0] == "kill-session" for c in calls) and "a" in w.pending


def test_failed_kill_fails_the_pass(env):
    import pytest

    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    w = watcher()
    w.tm = lambda *a, **k: SimpleNamespace(returncode=1 if a[0] == "kill-session" else 0, stdout="", stderr="")
    with pytest.raises(RuntimeError):
        w.stage()


def test_lane_placed_again_since_the_pass_read_it_keeps_its_session(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    w = watcher()
    calls = []
    w.tm = lambda *a, **k: (calls.append(a), SimpleNamespace(returncode=0, stdout="", stderr=""))[1]
    run(env, "ledger", "send", "a", "more")  # queued again after this pass's snapshot would have said cleared
    w.end("a", "lane-a", "lanes/a.json")
    assert not any(c[0] == "kill-session" for c in calls)


def test_cleared_lane_another_host_holds_is_left_alone(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared", "--host", "elsewhere")
    sock = env["_sock"]
    subprocess.run(["tmux", "-L", sock, "new-session", "-d", "-s", "lane-a", "sleep 600"], check=True)
    assert run(env, "lane_watch", "--once").returncode == 0
    assert "lane-a" in sessions(env)


def test_place_with_settings_only_keeps_a_cleared_lane_cleared(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--model", "m1", "--role", "qa")
    assert r.returncode == 0 and "lane a stays cleared" in r.stdout
    rec = lane(env, "a")
    assert rec["state"] == "cleared" and rec["model"] == "m1" and rec["role"] == "qa"
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    assert r.returncode == 0 and lane(env, "a")["state"] == "cleared", "an item it already has is not new"
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "z|w")
    assert r.returncode == 0 and "stays" not in r.stdout and lane(env, "a")["state"] == "queued"


def test_place_with_settings_only_keeps_an_idle_lane_idle(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "idle")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--effort", "high")
    assert "lane a stays idle" in r.stdout and lane(env, "a")["state"] == "idle"


def test_place_on_a_live_lane_says_nothing(env):
    placed(env)
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--model", "m1")
    assert r.stdout == "" and lane(env, "a")["state"] == "queued"


def test_settings_only_place_still_wakes_a_lane_owed_its_items(env):
    """Items from a place whose message was never written are work: the lane is queued so the message reaches it."""
    from fleet import config
    from fleet.store import open_store, update

    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    st = open_store(config.load())
    update(st, "lanes/a.json", lambda c: dict(c, items=c["items"] + [dict(c["items"][0], title="z", notify=True)]))
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--model", "m1")
    assert r.returncode == 0 and "stays" not in r.stdout and lane(env, "a")["state"] == "queued"
    assert not any(i.get("notify") for i in lane(env, "a")["items"])


def test_watcher_state_write_does_not_undo_a_clear(env):
    """A clear written while the pass works on the lane survives the pass's own state write."""
    placed(env)
    assert run(env, "lane_watch", "--once").returncode == 0
    run(env, "ledger", "item", "a", "x", "--status", "done")
    w = watcher()
    real = w.deliver

    def deliver(slug):
        run(env, "ledger", "set", "a", "--state", "cleared")  # lands mid-pass, after the snapshot
        return real(slug)

    w.deliver = deliver
    w.tmux_time = lambda n, fmt: 1  # quiet for ages: the pass would turn the running lane idle
    w.stage()
    assert lane(env, "a")["state"] == "cleared"


def scripted(calls, box=""):
    def tm(*a, **k):
        calls.append(a)
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout="$1 7", stderr="")
        if a[0] == "capture-pane":
            return SimpleNamespace(returncode=0, stdout=box, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return tm


def test_owed_enter_that_did_not_register_is_typed_again_at_the_next_start(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    w = watcher()
    w.seen.add("k")
    w.pending["a"] = {"key": "k", "session": "$1 7"}
    calls = []
    rule = "\u2500" * 30
    w.tm = scripted(calls, "%s\n\u276f Message from the coordinator: hi\n%s\n" % (rule, rule))
    w.stage()
    assert any(c[0] == "kill-session" for c in calls)
    assert "k" not in w.seen and "k" not in watcher().seen, "the unsent message is delivered again, not lost"


def test_lane_moved_to_another_host_mid_pass_keeps_its_session(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    w = watcher()
    calls = []
    w.tm = scripted(calls)
    run(env, "ledger", "set", "a", "--host", "elsewhere")
    w.end("a", "lane-a", "lanes/a.json")
    assert not any(c[0] == "kill-session" for c in calls)


def test_clear_during_start_survives_the_start_write(env):
    placed(env)
    w = watcher()
    real = w.tm

    def tm(*a, **k):
        r = real(*a, **k)
        if a[0] == "new-session":
            run(env, "ledger", "set", "a", "--state", "cleared")
        return r

    w.tm = tm
    w.stage()
    assert lane(env, "a")["state"] == "cleared" and lane(env, "a")["session"] == "lane-a"
    w.tm = real
    w.stage()
    assert "lane-a" not in sessions(env) and lane(env, "a")["session"] == ""


def test_stale_session_name_of_an_ended_cleared_lane_is_emptied(env):
    from fleet import config
    from fleet.store import open_store, update

    placed(env)
    update(open_store(config.load()), "lanes/a.json", lambda c: dict(c, state="cleared", session="lane-a"))
    assert run(env, "lane_watch", "--once").returncode == 0
    assert lane(env, "a")["session"] == "" and "lane-a" not in sessions(env)


def test_settings_only_place_message_fits_the_state(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "idle")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--model", "m2")
    assert "--state queued" not in r.stdout and "keeps the settings it started with" in r.stdout


def test_requeued_lane_keeps_its_unsent_text_marked_delivered(env):
    """An Enter that did not register, then a send before the kill: the session stays and the text is not typed twice."""
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared")
    w = watcher()
    w.seen.add("k")
    w.pending["a"] = {"key": "k", "session": "$1 7"}
    calls = []
    rule = "\u2500" * 30
    tm = scripted(calls, "%s\n\u276f Message from the coordinator: hi\n%s\n" % (rule, rule))

    def requeue_on_capture(*a, **k):
        if a[0] == "capture-pane" and lane(env, "a")["state"] == "cleared":
            run(env, "ledger", "send", "a", "more")
        return tm(*a, **k)

    w.tm = requeue_on_capture
    w.end("a", "lane-a", "lanes/a.json")
    assert not any(c[0] == "kill-session" for c in calls) and "k" in w.seen


def test_lane_moved_away_gets_no_owed_enter(env):
    placed(env)
    run(env, "ledger", "set", "a", "--state", "cleared", "--host", "elsewhere")
    w = watcher()
    w.seen.add("k")
    w.pending["a"] = {"key": "k", "session": "$1 7"}
    calls = []
    w.tm = scripted(calls)
    w.end("a", "lane-a", "lanes/a.json")
    assert not any(c[0] in ("send-keys", "kill-session") for c in calls)


def marker_of(env):
    import os

    return os.path.join(env["_tmp"], "lanes", "a", ".started")


def args_claude(env):
    """A stand-in for claude that writes the arguments of each start to a file and runs."""
    import os

    d = os.path.join(env["_tmp"], "argsbin")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "claude")
    with open(p, "w") as f:
        f.write('#!/bin/sh\necho "$@" >> %s\nexec sleep 600\n' % os.path.join(env["_tmp"], "claude-args"))
    os.chmod(p, 0o755)
    return p, os.path.join(env["_tmp"], "claude-args")


def test_cleared_lane_drops_its_marker_so_the_next_start_is_fresh(env):
    import os

    cmd, log = args_claude(env)
    e = dict(env, FLEET_LANE_CMD=cmd)
    placed(e)
    assert run(e, "lane_watch", "--once").returncode == 0 and "lane-a" in sessions(e)
    assert os.path.exists(marker_of(e)), "a lane that ran resumes while it is not cleared"
    run(e, "ledger", "set", "a", "--state", "cleared")
    r = run(e, "lane_watch", "--once")
    assert r.returncode == 0 and "lane-a" not in sessions(e)
    assert not os.path.exists(marker_of(e)) and "its next start is fresh" in r.stdout, r.stdout
    run(e, "ledger", "set", "a", "--state", "queued")
    time.sleep(3.2)  # FLEET_LANE_RETRY_S
    assert run(e, "lane_watch", "--once").returncode == 0 and "lane-a" in sessions(e)
    with open(log) as f:
        starts = f.read().splitlines()
    assert len(starts) == 2 and not any("--continue" in a for a in starts), starts


def test_lane_cleared_with_no_session_loses_its_marker_on_the_next_pass(env):
    import os

    placed(env)
    os.makedirs(os.path.dirname(marker_of(env)), exist_ok=True)
    with open(marker_of(env), "w") as f:
        f.write("2026-12-23T11:23:58Z")
    run(env, "ledger", "set", "a", "--state", "cleared")
    assert run(env, "lane_watch", "--once").returncode == 0
    assert sessions(env) == [] and not os.path.exists(marker_of(env))


def test_a_lane_that_is_not_cleared_keeps_its_marker(env):
    import os

    placed(env)
    assert run(env, "lane_watch", "--once").returncode == 0
    run(env, "ledger", "item", "a", "x", "--status", "done")
    assert run(env, "lane_watch", "--once").returncode == 0
    assert lane(env, "a")["state"] in ("idle", "running") and os.path.exists(marker_of(env))


def with_marker(env):
    import os

    os.makedirs(os.path.dirname(marker_of(env)), exist_ok=True)
    with open(marker_of(env), "w") as f:
        f.write("2026-12-23T11:23:58Z")


def test_idle_path_clear_drops_the_marker(env):
    import os

    placed(env)
    assert run(env, "lane_watch", "--once").returncode == 0 and "lane-a" in sessions(env)
    assert os.path.exists(marker_of(env))
    w = watcher()
    w.idle_s = -1
    w.stage()
    assert "lane-a" not in sessions(env) and lane(env, "a")["state"] == "cleared"
    assert not os.path.exists(marker_of(env)), "the idle path clears the lane and its next start is fresh"


def test_idle_or_queued_lane_with_no_session_keeps_its_marker(env):
    import os

    placed(env)
    with_marker(env)
    for state in ("idle", "queued", "running"):
        run(env, "ledger", "set", "a", "--state", state)
        w = watcher()
        w.start = lambda lane: None  # no session: only the sweep is under test
        w.stage()
        assert os.path.exists(marker_of(env)), state


def test_cleared_lane_held_by_another_host_keeps_its_marker(env):
    import os

    placed(env)
    with_marker(env)
    run(env, "ledger", "set", "a", "--state", "cleared", "--host", "elsewhere")
    assert run(env, "lane_watch", "--once").returncode == 0
    assert os.path.exists(marker_of(env)), "another machine's lane is not touched here"


def test_a_marker_that_cannot_be_removed_does_not_fail_the_pass(env, capsys):
    import os

    placed(env)
    run(env, "ledger", "place", "b", "--name", "B", "--request", "r", "--item", "x|y")
    os.makedirs(marker_of(env))  # a .started that is a directory: os.remove raises IsADirectoryError
    run(env, "ledger", "set", "a", "--state", "cleared")
    first = run(env, "lane_watch", "--once")
    assert first.returncode == 0, first.stderr
    assert "lane-b" in sessions(env), "the other lanes are still handled in that pass"
    assert "could not remove its .started marker" in first.stderr
    w = watcher()
    w.stage()
    w.stage()
    assert capsys.readouterr().err.count("could not remove its .started marker") == 1, "told once per lane"
