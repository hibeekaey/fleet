"""A cleared lane's session ends on its own; a place that brings no new items does not wake a finished lane."""

import subprocess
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
