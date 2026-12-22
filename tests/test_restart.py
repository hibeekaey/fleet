import json
import os
import signal
import subprocess
import time

from conftest import popen, run


def sessions(e):
    r = subprocess.run(
        ["tmux", "-L", e["_sock"], "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True
    )
    return r.stdout.split()


def pane(e, n):
    return subprocess.run(
        ["tmux", "-L", e["_sock"], "capture-pane", "-p", "-t", "=" + n + ":"], capture_output=True, text=True
    ).stdout


def wait(cond, t=15):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def lane(e, s):
    return json.loads(run(e, "ledger", "lane", s).stdout)


def stop(p, sig=signal.SIGKILL):
    p.send_signal(sig)
    out, _ = p.communicate(timeout=10)
    return out


def test_killed_watcher_resumes_without_duplicates(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "place", "b", "--name", "B", "--request", "r", "--item", "x|y")
    w1 = popen(env, "lane_watch")
    assert wait(
        lambda: (
            sorted(sessions(env)) == ["lane-a", "lane-b"]
            and lane(env, "a")["state"] == "running"
            and lane(env, "b")["state"] == "running"
        )
    ), (
        sessions(env),
        lane(env, "a")["state"],
        lane(env, "b")["state"],
        w1.poll(),
        w1.poll() is not None and w1.stdout.read(),
    )
    run(env, "ledger", "send", "a", "first message")
    assert wait(lambda: pane(env, "lane-a").count("first message") == 1), (pane(env, "lane-a"), w1.poll())
    out1 = stop(w1)
    assert out1.count("started lane-a") == 1 and out1.count("started lane-b") == 1
    run(env, "ledger", "send", "a", "second message")
    w2 = popen(env, "lane_watch")
    if not wait(lambda: "second message" in pane(env, "lane-a")):
        raise AssertionError((stop(w2), pane(env, "lane-a"), sessions(env)))
    assert "Message from the coordinator: second message" in pane(env, "lane-a").splitlines()
    time.sleep(2)
    w3 = run(env, "lane_watch", "--once")
    assert w3.returncode != 0 and "another watcher holds" in w3.stderr
    out2 = stop(w2, signal.SIGTERM)
    assert w2.returncode == 0
    assert "started" not in out2, out2
    assert sorted(sessions(env)) == ["lane-a", "lane-b"]
    p = pane(env, "lane-a")
    assert p.count("first message") == 1 and p.count("second message") == 1, p


def test_failed_delivery_is_not_recorded(env, monkeypatch):
    from types import SimpleNamespace

    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "send", "a", "hello")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    monkeypatch.setattr(lane_watch.time, "sleep", lambda *a: None)
    w.tm = lambda *a, **k: SimpleNamespace(returncode=1, stdout="0", stderr="")
    assert w.deliver("a") is False and w.seen == set()
    w.tm = lambda *a, **k: SimpleNamespace(returncode=1 if "-l" in a else 0, stdout="0", stderr="")
    assert w.deliver("a") is False and w.seen == set() and w.pending == {}
    calls = []

    def enter_fails(*a, **k):
        calls.append(a)
        return SimpleNamespace(returncode=1 if a[-1] == "Enter" else 0, stdout="0", stderr="")

    w.tm = enter_fails
    assert w.deliver("a") is True and len(w.seen) == 1 and w.pending["a"]["key"] == next(iter(w.seen))
    w.tm = lambda *a, **k: (calls.append(a), SimpleNamespace(returncode=0, stdout="0", stderr=""))[1]
    calls.clear()
    assert w.deliver("a") is True and w.pending == {}, "the owed Enter completes a delivery"
    assert [c for c in calls if "-l" in c] == [] and any(c[-1] == "Enter" for c in calls)
    run(env, "ledger", "send", "a", "second")
    calls.clear()
    assert w.deliver("a") is True and len(w.seen) == 2
    assert len([c for c in calls if "-l" in c]) == 1


def test_dead_session_is_restarted_once(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    assert run(env, "lane_watch", "--once").returncode == 0
    assert sessions(env) == ["lane-a"]
    assert os.path.exists(os.path.join(env["_tmp"], "lanes", "a", ".started"))
    # a pass sees it running, so it started; a session gone before any pass saw it is a failed start (test_failed_starts)
    assert run(env, "lane_watch", "--once").returncode == 0
    subprocess.run(["tmux", "-L", env["_sock"], "kill-session", "-t", "=lane-a"])
    assert run(env, "lane_watch", "--once").returncode == 0
    assert sessions(env) == []
    for _ in range(3):
        run(env, "lane_watch", "--once")
    assert sessions(env) == []
    time.sleep(3.2)
    for _ in range(3):
        run(env, "lane_watch", "--once")
    assert sessions(env) == ["lane-a"]


def test_second_watcher_on_same_lanes_is_refused_even_with_other_state(env, tmp_path):
    w1 = popen(env, "lane_watch")
    time.sleep(1.5)
    other = dict(env, XDG_STATE_HOME=str(tmp_path / "other-state"))
    r = run(other, "lane_watch", "--once")
    stop(w1, signal.SIGTERM)
    assert r.returncode != 0 and "another watcher holds" in r.stderr


def test_once_fails_loudly(env):
    bad = dict(env, FLEET_LANE_CMD="sh -c 'sleep 600' x")
    os.makedirs(os.path.join(env["_tmp"], "store", "ledger", "lanes"), exist_ok=True)
    with open(os.path.join(env["_tmp"], "store", "ledger", "lanes", "broken.json"), "w") as f:
        f.write("{not json")
    r = run(bad, "lane_watch", "--once")
    assert r.returncode == 1 and "failed pass" in r.stderr
    os.remove(os.path.join(env["_tmp"], "store", "ledger", "lanes", "broken.json"))


def test_failed_start_fails_the_pass(env):
    from types import SimpleNamespace

    import pytest

    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.tm = lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="no server")
    with pytest.raises(RuntimeError, match="1 lane start"):
        w.stage()
    run(env, "ledger", "place", "b", "--name", "B", "--request", "r", "--item", "x|y")
    fake = os.path.join(env["_tmp"], "fakebin")
    os.makedirs(fake)
    with open(os.path.join(fake, "tmux"), "w") as f:
        f.write("#!/bin/sh\necho refused >&2\nexit 1\n")
    os.chmod(os.path.join(fake, "tmux"), 0o755)
    bad = dict(env, PATH=fake + os.pathsep + env["PATH"])
    r = run(bad, "lane_watch", "--once")
    assert r.returncode == 1 and "failed pass" in r.stderr, r.stderr


def test_command_that_exits_at_once_is_a_failed_start(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    r = run(dict(env, FLEET_LANE_CMD="false"), "lane_watch", "--once")
    assert r.returncode == 1 and "exited at once" in r.stderr
    assert lane(env, "a")["state"] == "queued"


def test_failed_clear_keeps_the_lane(env):
    from types import SimpleNamespace

    import pytest

    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.idle_s = -1

    def tm(*a, **k):
        if a[0] == "kill-session":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout="1", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    w.tm = tm
    with pytest.raises(RuntimeError):
        w.stage()
    assert lane(env, "a")["state"] != "cleared"


def test_unreadable_claude_json_is_left_alone(env):
    from fleet import config, lane_watch

    cj = os.path.join(env["HOME"], ".claude.json")
    with open(cj, "w") as f:
        f.write("{half")
    cfg = config.load()
    lane_watch.Watcher(cfg, lane_watch.open_store(cfg)).trust("/x")
    assert open(cj).read() == "{half"


def test_kill_between_text_and_enter_sends_only_the_enter_after_restart(env):
    from types import SimpleNamespace

    import pytest

    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "send", "a", "hello")
    cfg = config.load()

    class Killed(BaseException):
        pass

    def dies_at_enter(*a, **k):
        if a[-1] == "Enter":
            raise Killed()
        return SimpleNamespace(returncode=0, stdout="0", stderr="")

    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.tm = dies_at_enter
    with pytest.raises(Killed):
        w.deliver("a")
    calls = []
    w2 = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w2.tm = lambda *a, **k: (calls.append(a), SimpleNamespace(returncode=0, stdout="0", stderr=""))[1]
    w2.deliver("a")
    keys = [c for c in calls if c[0] == "send-keys"]
    assert keys and keys[0][-1] == "Enter" and not any("-l" in c for c in keys)


def test_claude_json_keeps_its_mode_and_odd_shapes_are_left_alone(env):
    from fleet import config, lane_watch

    cj = os.path.join(env["HOME"], ".claude.json")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    with open(cj, "w") as f:
        f.write('{"projects": []}')
    w.trust("/x")
    assert open(cj).read() == '{"projects": []}'
    with open(cj, "w") as f:
        f.write('{"projects": {}}')
    os.chmod(cj, 0o600)
    w.trust("/x")
    assert os.stat(cj).st_mode & 0o777 == 0o600
    assert '"hasTrustDialogAccepted": true' in open(cj).read()


def test_kill_after_the_mark_but_before_typing_sends_no_lone_enter(env):
    from types import SimpleNamespace

    import pytest

    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "send", "a", "hello")
    cfg = config.load()

    class Killed(BaseException):
        pass

    def dies_at_typing(*a, **k):
        if "-l" in a:
            raise Killed()
        return SimpleNamespace(returncode=0, stdout="0", stderr="")

    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.tm = dies_at_typing
    with pytest.raises(Killed):
        w.deliver("a")
    calls = []
    w2 = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    assert "a" in w2.pending
    w2.tm = lambda *a, **k: (calls.append(a), SimpleNamespace(returncode=0, stdout="0", stderr=""))[1]
    assert w2.deliver("a") is True
    keys = [c for c in calls if c[0] == "send-keys"]
    assert "-l" in keys[0] and keys[1][-1] == "Enter" and len(keys) == 2


def test_owed_enter_for_a_replaced_session_retypes_the_message(env):
    from types import SimpleNamespace

    import pytest

    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "send", "a", "hello")
    cfg = config.load()

    class Killed(BaseException):
        pass

    def session(sid):
        def tm(*a, **k):
            if a[0] == "display-message":
                return SimpleNamespace(returncode=0, stdout=sid if "session_id" in a[-1] else "0", stderr="")
            if a[-1] == "Enter" and sid == "$1old":
                raise Killed()
            calls.append(a)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        return tm

    calls = []
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.tm = session("$1old")
    with pytest.raises(Killed):
        w.deliver("a")
    calls.clear()
    w2 = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w2.tm = session("$2new")
    assert w2.deliver("a") is True
    keys = [c for c in calls if c[0] == "send-keys"]
    assert len(keys) == 2 and "-l" in keys[0] and "hello" in keys[0][-1] and keys[1][-1] == "Enter"
    assert w2.pending == {}


def test_adopted_session_gets_the_resume_marker(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    subprocess.run(["tmux", "-L", env["_sock"], "new-session", "-d", "-s", "lane-a", "sleep 600"], check=True)
    marker = os.path.join(env["_tmp"], "lanes", "a", ".started")
    assert not os.path.exists(marker)
    assert run(env, "lane_watch", "--once").returncode == 0
    assert os.path.exists(marker) and sessions(env) == ["lane-a"]


def test_kill_before_the_marker_then_dead_session_starts_fresh_with_nothing_lost(env):
    from types import SimpleNamespace

    import pytest

    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "send", "a", "hello")
    cfg = config.load()

    class Killed(BaseException):
        pass

    def dies_after_new_session(*a, **k):
        if a[0] == "new-session":
            raise Killed()
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.tm = dies_after_new_session
    with pytest.raises(Killed):
        w.stage()
    w2 = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    assert w2.seen == set() and not os.path.exists(os.path.join(env["_tmp"], "lanes", "a", ".started"))


def test_consecutive_failed_passes_stop_the_watcher(env, monkeypatch):
    import pytest

    from fleet import lane_watch

    n = []

    def boom(self):
        n.append(1)
        raise RuntimeError("ledger down")

    monkeypatch.setattr(lane_watch.Watcher, "stage", boom)
    monkeypatch.setattr(lane_watch.time, "sleep", lambda *a: None)
    with pytest.raises(SystemExit) as e:
        lane_watch.main([])
    assert len(n) == lane_watch.MAX_FAILS == 30 and "30 failed pass" in str(e.value)


def test_continue_only_for_the_claude_program(env):
    from fleet import config, lane_watch

    cfg = config.load()
    for cmd, want in (
        ("claude --model opus", True),
        ("/usr/local/bin/claude -p", True),
        ("sh -c 'run-claude-like-thing'", False),
        ("/opt/claude-tools/agent", False),
    ):
        cfg["lanes"]["command"] = cmd
        assert lane_watch.Watcher(cfg, lane_watch.open_store(cfg)).is_claude is want, cmd
