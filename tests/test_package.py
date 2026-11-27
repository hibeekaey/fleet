import json
import os
import time
import tomllib
from types import SimpleNamespace

import pytest
from conftest import SRC, popen, run


def lane(e, s):
    return json.loads(run(e, "ledger", "lane", s).stdout)


def inbox(e, s):
    d = os.path.join(e["_tmp"], "store", "ledger", "lanes", s, "inbox")
    return [json.load(open(os.path.join(d, f)))["text"] for f in sorted(os.listdir(d))] if os.path.isdir(d) else []


def test_tools_accept_the_install_section(env):
    with open(env["FLEET_CONFIG"], "a") as f:
        f.write('[install]\nroles = ["coordinator", "lanes"]\nmanage_cloud = false\n')
    r = run(env, "ledger", "show")
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    "line,key",
    [
        ("idle_days = 'three'", "lanes.idle_days"),
        ("poll_seconds = true", "lanes.poll_seconds"),
        ("home = 5", "lanes.home"),
        ("stall_minutes = '30'", "lanes.stall_minutes"),
    ],
)
def test_wrong_type_names_the_key(tmp_path, monkeypatch, line, key):
    from fleet import config

    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nbucket = 'b'\n[lanes]\n%s\n" % line)
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    with pytest.raises(SystemExit) as e:
        config.load()
    assert key in str(e.value)


def test_whole_numbers_are_fine_for_number_keys(tmp_path, monkeypatch):
    from fleet import config

    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nbucket = 'b'\n[lanes]\nidle_days = 3\nstall_minutes = 45\n")
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    c = config.load()
    assert c["lanes"]["idle_days"] == 3.0 and c["lanes"]["stall_minutes"] == 45.0


def test_example_carries_every_install_key():
    ex = tomllib.load(open(os.path.join(SRC, "fleet.example.toml"), "rb"))
    inst = ex.get("install", {})
    for k in (
        "roles",
        "manage_cloud",
        "project",
        "location",
        "service_account",
        "map_service_account",
        "retention_days",
    ):
        assert k in inst, k
    assert "lanes" in inst["roles"], "a copied example must start lanes"


def test_example_loads_as_is_once_a_bucket_is_set(tmp_path, monkeypatch):
    from fleet import config

    p = tmp_path / "fleet.toml"
    p.write_text(open(os.path.join(SRC, "fleet.example.toml")).read().replace('bucket = ""', 'bucket = "example-b"'))
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    assert config.load()["store"]["bucket"] == "example-b"


def test_place_on_a_lane_with_items_sends_the_new_items(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "first|one")
    assert inbox(env, "a") == []
    run(env, "ledger", "set", "a", "--state", "running")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "first|one", "--item", "second|two")
    msgs = inbox(env, "a")
    assert len(msgs) == 1 and "second (done when: two)" in msgs[0] and "first" not in msgs[0]
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "second|two")
    assert len(inbox(env, "a")) == 1


def fake_tm(activity, killed):
    def tm(*a, **k):
        if a[0] == "kill-session":
            killed.append(a)
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout=str(activity), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return tm


def test_a_delivered_message_resets_the_idle_clock(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.idle_s = 3600
    old = int(time.time()) - 7200
    killed = []
    w.tm = fake_tm(old, killed)

    def deliver(slug):  # as the real one: the message is typed, then last_active is written
        lane_watch.update(w.st, "lanes/%s.json" % slug, lambda c: dict(c, last_active=lane_watch.now()))
        return True

    w.deliver = deliver
    lanes_json = os.path.join(env["_tmp"], "store", "ledger", "lanes", "a.json")
    d = json.load(open(lanes_json))
    d["last_active"] = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(old))
    json.dump(d, open(lanes_json, "w"))
    w.stage()
    assert killed == [] and lane(env, "a")["state"] != "cleared"
    assert lane(env, "a")["last_active"] > d["last_active"], "the delivery is recorded as activity"
    d = json.load(open(lanes_json))
    d["last_active"] = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(old))
    json.dump(d, open(lanes_json, "w"))
    w.deliver = lambda slug: False
    w.stage()
    assert killed and lane(env, "a")["state"] == "cleared"


def test_a_quiet_lane_with_open_items_gets_one_status_check(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.stall_s = 60
    w.started_at = time.time() - 3600  # a watcher that has been up a while
    typed = []
    base = fake_tm(int(time.time()) - 120, [])

    def tm(*a, **k):
        if a[0] == "send-keys" and "-l" in a:
            typed.append(a[-1])
        return base(*a, **k)

    w.tm = tm
    w.deliver = lambda slug: False
    w.stage()
    w.stage()
    assert len(typed) == 1 and "quiet for 1 minutes" in typed[0]
    msgs = os.listdir(os.path.join(env["_tmp"], "store", "ledger", "messages"))
    assert len([m for m in msgs if m.endswith("-a-lane.json")]) == 1
    run(env, "ledger", "item", "a", "x", "--status", "done")
    w.nudged.clear()
    w.stage()
    assert len(typed) == 1, "a lane with no open items is not nudged"


def test_coord_watch_reports_each_event_once_across_restarts(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "ask", "a", "which colour?")
    r = run(env, "coord_watch", "--once")
    assert r.returncode == 0 and "MSG a question | which colour?" in r.stdout
    assert run(env, "coord_watch", "--once").stdout == ""
    run(env, "ledger", "ask", "a", "stuck", "--item", "x")
    r = run(env, "coord_watch", "--once")
    assert "BLOCKED a | x | stuck" in r.stdout and "MSG a blocked | stuck" in r.stdout
    run(env, "ledger", "item", "a", "x", "--status", "done", "--verdict", "fine")
    r = run(env, "coord_watch", "--once")
    assert r.stdout.strip() == "DONE a"
    run(env, "ledger", "set", "a", "--state", "cleared")
    assert run(env, "coord_watch", "--once").stdout.strip() == "CLEARED a"


def test_coord_watch_noprogress_and_one_run_per_state(env, tmp_path):
    from fleet import config, coord_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    st = coord_watch.open_store(config.load(), readonly=True)
    S, out = coord_watch.load_state(str(tmp_path / "none.json")), []
    t = time.time()
    coord_watch.scan(st, S, 60, out.append, t=t)
    coord_watch.scan(st, S, 60, out.append, t=t + 30)
    coord_watch.scan(st, S, 60, out.append, t=t + 90)
    coord_watch.scan(st, S, 60, out.append, t=t + 100)
    assert out == ["NOPROGRESS a 1 | x"]
    w = popen(env, "coord_watch", "--poll", "30")
    time.sleep(1.5)
    r = run(env, "coord_watch", "--once")
    w.kill()
    w.communicate(timeout=10)
    assert r.returncode != 0 and "another watch holds" in r.stderr


def test_coord_watch_reads_an_older_state_file(env, tmp_path):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "ask", "a", "old question")
    name = [
        m for m in os.listdir(os.path.join(env["_tmp"], "store", "ledger", "messages")) if m.endswith("-lane.json")
    ][0]
    sp = tmp_path / "old.json"
    sp.write_text(json.dumps({"msgs": ["ledger/messages/" + name], "blocked": [], "lanes": {}}))
    r = run(env, "coord_watch", "--once", "--state", str(sp))
    assert "old question" not in r.stdout


def hook(env, payload, *args, extra=None):
    import subprocess
    import sys

    e = {k: v for k, v in env.items() if not k.startswith("_")}
    e.update(extra or {})
    return subprocess.run(
        [sys.executable, "-m", "fleet.coord_hook", *args],
        input=json.dumps(payload),
        env=e,
        capture_output=True,
        text=True,
    )


def test_coord_hook_tells_only_a_coordinator_to_keep_the_watch(env):
    ev = {"session_id": "abc-123", "hook_event_name": "UserPromptSubmit", "prompt": "hi"}
    r = hook(env, ev)
    assert r.returncode == 0 and r.stdout == ""
    assert hook(env, ev, "--mark").returncode == 0
    r = hook(env, ev)
    out = json.loads(r.stdout)["hookSpecificOutput"]
    assert (
        out["hookEventName"] == "UserPromptSubmit"
        and "fleet-coord-watch" in out["additionalContext"]
        and "Monitor" in out["additionalContext"]
    )
    assert "start it again" in out["additionalContext"]
    r = hook(env, dict(ev, hook_event_name="SessionStart"))
    assert json.loads(r.stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert hook(env, {"session_id": "other"}).stdout == ""
    assert hook(env, {"session_id": "other"}, extra={"FLEET_COORDINATOR_SESSION": "1"}).stdout != ""
    hook(env, ev, "--unmark")
    assert hook(env, ev).stdout == ""


def test_coord_hook_never_blocks_on_bad_input(env):
    import subprocess
    import sys

    e = {k: v for k, v in env.items() if not k.startswith("_")}
    r = subprocess.run(
        [sys.executable, "-m", "fleet.coord_hook"], input="{not json", env=e, capture_output=True, text=True
    )
    assert r.returncode == 0 and r.stdout == ""
    assert hook(env, {"session_id": "../../etc"}, "--mark").returncode != 0


def test_hook_setup_keeps_other_settings_and_is_repeatable(tmp_path):
    import subprocess
    import sys

    p = tmp_path / "settings.json"
    other = {
        "model": "x",
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/usr/bin/mine"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "/usr/bin/stop"}]}],
        },
    }
    p.write_text(json.dumps(other))

    def go(*a):
        r = subprocess.run(
            [
                sys.executable,
                "-m",
                "fleet.claude_hook_setup",
                "--settings",
                str(p),
                "--command",
                "/b/fleet-coord-hook",
                *a,
            ],
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=SRC),
        )
        return r.stdout.strip()

    assert go("--add") == "changed"
    s = json.loads(p.read_text())
    cmds = {ev: [h["command"] for g in s["hooks"][ev] for h in g["hooks"]] for ev in s["hooks"]}
    assert cmds["UserPromptSubmit"] == ["/usr/bin/mine", "/b/fleet-coord-hook"] and cmds["SessionStart"] == [
        "/b/fleet-coord-hook"
    ]
    assert cmds["Stop"] == ["/usr/bin/stop"] and s["model"] == "x"
    assert go("--add") == "unchanged"
    assert go("--remove") == "changed"
    assert json.loads(p.read_text()) == other
    assert go("--remove") == "unchanged"


def test_place_message_that_failed_is_sent_on_the_next_place(env, monkeypatch):
    from fleet import config, ledger, store

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "first|one")
    st = store.open_store(config.load())
    real = st.write

    def broken(name, obj, gen):
        if "/inbox/" in name:
            raise OSError("store refused")
        return real(name, obj, gen)

    st.write = broken
    with pytest.raises(OSError):
        ledger.run(
            ledger.parser().parse_args(["place", "a", "--name", "A", "--request", "r", "--item", "second|two"]), st
        )
    assert inbox(env, "a") == [] and any(i.get("notify") for i in lane(env, "a")["items"])
    st.write = real
    ledger.run(ledger.parser().parse_args(["place", "a", "--name", "A", "--request", "r", "--item", "second|two"]), st)
    msgs = inbox(env, "a")
    assert len(msgs) == 1 and "second" in msgs[0] and not any(i.get("notify") for i in lane(env, "a")["items"])


def test_failed_stall_check_is_retried_next_pass(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.stall_s = 60
    w.started_at = time.time() - 3600  # a watcher that has been up a while
    base, fail, typed = fake_tm(int(time.time()) - 120, []), [True], []

    def tm(*a, **k):
        if a[0] == "send-keys" and a[-1] == "Enter" and fail[0]:
            return SimpleNamespace(returncode=1, stdout="", stderr="gone")
        if a[0] == "send-keys" and "-l" in a:
            typed.append(a[-1])
        return base(*a, **k)

    w.tm, w.deliver = tm, (lambda slug: False)
    w.stage()
    assert "a" not in w.nudged
    fail[0] = False
    w.stage()
    assert "a" in w.nudged and len(typed) == 2


def test_place_refuses_a_duplicate_title(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|one", "--item", "x|two")
    assert r.returncode != 0 and "given twice" in r.stderr
    assert run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|one").returncode == 0
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|another")
    assert r.returncode != 0 and "already has an item titled" in r.stderr
    assert run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|one").returncode == 0
    assert [i["title"] for i in lane(env, "a")["items"]] == ["x"]


def test_items_from_another_request_bring_its_words(env):
    run(env, "ledger", "request", "r1", "--name", "First", "--words", "build the first thing")
    run(env, "ledger", "request", "r2", "--name", "Second", "--words", "now the second thing")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r1", "--item", "x|one")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r2", "--item", "y|two")
    assert r.returncode == 0, r.stderr
    rec = lane(env, "a")
    assert rec["request"] == "r1" and rec["requests"] == ["r1", "r2"]
    assert [i.get("request") for i in rec["items"]] == [None, "r2"]
    msgs = inbox(env, "a")
    assert (
        len(msgs) == 1 and "y (done when: two)" in msgs[0] and "Second" in msgs[0] and "now the second thing" in msgs[0]
    )
    req2 = json.load(open(os.path.join(env["_tmp"], "store", "ledger", "requests", "r2.json")))
    assert req2["lanes"] == ["a"]


def test_state_update_never_moves_the_clock_back(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    old = int(time.time()) - 7200
    w.tm, w.idle_s = fake_tm(old, []), 3600
    lanes_json = os.path.join(env["_tmp"], "store", "ledger", "lanes", "a.json")
    d = json.load(open(lanes_json))
    d["last_active"], d["state"] = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(old)), "queued"
    json.dump(d, open(lanes_json, "w"))
    fresh = []

    def deliver(slug):
        lane_watch.update(w.st, "lanes/%s.json" % slug, lambda c: dict(c, last_active=lane_watch.now()))
        fresh.append(lane(env, "a")["last_active"])
        return True

    w.deliver = deliver
    w.stage()
    rec = lane(env, "a")
    assert rec["state"] == "running" and rec["last_active"] >= fresh[0]


def test_a_completed_owed_enter_counts_as_a_delivery(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    old = int(time.time()) - 7200
    w.tm = fake_tm(old, [])
    key = cfg["store"]["prefix"] + "lanes/a/inbox/m.json"
    w.seen, w.pending = {key}, {"a": {"key": key, "session": str(old)}}
    before = lane(env, "a")["last_active"]
    time.sleep(1.1)
    assert w.deliver("a") is True
    assert "a" not in w.pending and lane(env, "a")["last_active"] > before


def test_same_title_from_another_request_is_refused(env):
    run(env, "ledger", "request", "r1", "--name", "One", "--words", "w")
    run(env, "ledger", "request", "r2", "--name", "Two", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r1", "--item", "x|same")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r2", "--item", "x|same")
    assert r.returncode != 0 and "from request r1" in r.stderr
    assert run(env, "ledger", "place", "a", "--name", "A", "--request", "r1", "--item", "x|same").returncode == 0


def test_a_delivery_never_moves_a_later_clock_back(env, monkeypatch):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "send", "a", "hello")
    lanes_json = os.path.join(env["_tmp"], "store", "ledger", "lanes", "a.json")
    d = json.load(open(lanes_json))
    d["last_active"] = "29990101T000000Z"
    json.dump(d, open(lanes_json, "w"))
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    monkeypatch.setattr(lane_watch.time, "sleep", lambda *a: None)
    w.tm = fake_tm(int(time.time()) - 7200, [])
    assert w.deliver("a") is True
    assert lane(env, "a")["last_active"] == "29990101T000000Z"


def test_no_stall_check_right_after_a_watcher_restart(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.stall_s = 60
    typed = []
    base = fake_tm(int(time.time()) - 3600, [])

    def tm(*a, **k):
        if a[0] == "send-keys" and "-l" in a:
            typed.append(a[-1])
        return base(*a, **k)

    w.tm, w.deliver = tm, (lambda slug: False)
    w.stage()
    assert typed == [], "a watcher that just started does not count the pane's old quiet time"
    w.started_at -= 120
    w.stage()
    assert len(typed) == 1, "once the watcher has been up a full stall period, the check is sent"


def test_no_stall_check_right_after_an_idle_lane_gets_a_message(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "idle")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.stall_s, w.started_at = 60, time.time() - 3600
    typed = []
    base = fake_tm(int(time.time()) - 3600, [])

    def tm(*a, **k):
        if a[0] == "send-keys" and "-l" in a:
            typed.append(a[-1])
        return base(*a, **k)

    def deliver(slug):
        lane_watch.update(w.st, "lanes/%s.json" % slug, lambda c: dict(c, last_active=lane_watch.now()))
        return True

    w.tm, w.deliver = tm, deliver
    w.stage()
    assert lane(env, "a")["state"] == "running"
    w.deliver = lambda slug: False
    w.stage()
    w.stage()
    assert typed == [], "the message and the move to running restart the stall clock"
    w.woke["a"] -= 120
    w.stage()
    assert len(typed) == 1


def test_coord_watch_wakes_on_a_wait_written_in_a_verdict(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y", "--item", "z|q")
    assert run(env, "coord_watch", "--once").stdout == ""
    run(
        env, "ledger", "item", "a", "x", "--status", "doing", "--verdict", "Built; waiting on the coordinator's install"
    )
    r = run(env, "coord_watch", "--once")
    assert r.stdout.strip() == "WAITING a | x | Built; waiting on the coordinator's install"
    assert run(env, "coord_watch", "--once").stdout == "", "reported once"
    run(env, "ledger", "item", "a", "x", "--status", "doing", "--verdict", "Still needs the coordinator to install it")
    assert run(env, "coord_watch", "--once").stdout.startswith("WAITING a | x | Still needs"), (
        "a changed wait is reported again"
    )
    run(
        env,
        "ledger",
        "item",
        "a",
        "z",
        "--status",
        "done",
        "--verdict",
        "done; waiting on the coordinator was resolved",
    )
    assert "WAITING a | z" not in run(env, "coord_watch", "--once").stdout, "done items are not waits"


def test_default_prompt_tells_a_lane_to_ask_when_it_waits():
    from fleet import config

    p = config.DEFAULT_PROMPT.format(lane_name="L", lane_slug="lane-x", request_name="R", request_words="W")
    assert "wait on the coordinator" in p and "`fleet-ledger ask lane-x <what you need>`" in p
    assert "only in a verdict" in p


def started(calls):
    return [a for a in calls if a and a[0] == "new-session"]


def host_watcher(env, host):
    from fleet import config, lane_watch

    cfg = config.load()
    cfg["lanes"]["host"] = host
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    calls, alive = [], set()

    def tm(*a, **k):
        calls.append(a)
        if a[0] == "has-session":
            return SimpleNamespace(returncode=0 if a[-1].lstrip("=") in alive else 1, stdout="", stderr="")
        if a[0] == "new-session":
            alive.add(a[a.index("-s") + 1])
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout=str(int(time.time())), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    w.tm, w.calls, w.alive_set = tm, calls, alive
    return w


def test_two_watchers_race_for_one_lane_and_exactly_one_starts_it(env, monkeypatch):
    from fleet import lane_watch

    monkeypatch.setattr(lane_watch, "START_CHECK_S", 0)
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    one, two = host_watcher(env, "vm-one"), host_watcher(env, "vm-two")
    real_write, raced = two.st.write, []

    def write(name, obj, gen):  # vm-one claims the lane between vm-two's read and its write
        if name == "lanes/a.json" and not raced:
            raced.append(1)
            one.stage()
        return real_write(name, obj, gen)

    two.st.write = write
    two.stage()
    assert len(started(one.calls)) + len(started(two.calls)) == 1
    assert len(started(one.calls)) == 1 and lane(env, "a")["host"] == "vm-one"
    two.tried.clear()
    two.stage()
    assert started(two.calls) == [], "the other machine never starts it later either"


def test_a_lane_on_another_host_is_never_started_fed_or_cleared(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--host", "vm-one", "--state", "running")
    run(env, "ledger", "send", "a", "hello")
    two = host_watcher(env, "vm-two")
    two.alive_set.add("lane-a")
    two.idle_s = -1
    two.stage()
    assert [a for a in two.calls if a[0] in ("new-session", "send-keys", "kill-session")] == []
    assert lane(env, "a")["state"] == "running" and lane(env, "a")["host"] == "vm-one"


def test_a_live_lane_without_a_host_is_adopted_and_set_moves_it(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    one = host_watcher(env, "vm-one")
    one.alive_set.add("lane-a")
    one.stage()
    assert lane(env, "a")["host"] == "vm-one" and started(one.calls) == []
    r = run(env, "ledger", "set", "a", "--host", "vm-two")
    assert r.returncode == 0 and lane(env, "a")["host"] == "vm-two"
    assert run(env, "ledger", "set", "a").returncode != 0
    assert run(env, "ledger", "set", "a", "--host", "bad host").returncode != 0
    two = host_watcher(env, "vm-two")
    two.stage()
    assert len(started(two.calls)) == 1


def test_the_map_shows_each_lane_machine(env):
    from fleet import config, ledger_map
    from fleet.store import open_store

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--host", "vm-one")
    assert "on vm-one · " in ledger_map.Map(open_store(config.load(), readonly=True)).page()


def test_default_prompt_tells_a_lane_to_mark_a_resumed_item_doing():
    from fleet import config

    p = config.DEFAULT_PROMPT.format(lane_name="L", lane_slug="lane-x", request_name="R", request_words="W")
    assert "start or resume an item, including one that was blocked" in p
    assert "`fleet-ledger item lane-x <title> --status doing`" in p
