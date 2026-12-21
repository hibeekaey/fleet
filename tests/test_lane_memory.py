"""One lane cannot starve the host: each lane runs in its own capped scope, the watcher reports sustained memory
pressure and docker containers no live lane owns."""

import os
import re
import shlex
import subprocess
import time

import pytest
from conftest import run

from fleet import config, lane_watch


def set_lanes(env, **kv):
    """Replaces lanes keys the fixture config sets (TOML refuses a key twice)."""
    p = env["FLEET_CONFIG"]
    text = open(p).read()
    for k, v in kv.items():
        text = re.sub(r"(?m)^%s = .*$" % k, "%s = %s" % (k, v), text)
    open(p, "w").write(text)


def watcher():
    c = config.load()
    return lane_watch.Watcher(c, lane_watch.open_store(c))


def messages(w, kind):
    out = []
    for name in w.st.list("messages/"):
        m = w.st.read(name)[0]
        if m.get("kind") == kind:
            out.append(m)
    return out


def test_a_lane_runs_in_its_own_capped_scope_that_ends_with_it(env):
    cmd = lane_watch.scoped("claude 'say \"hi\"' | tee log", "lane-x", "1G", "2G")
    words = shlex.split(cmd)
    assert words[0] == "exec" and words[-3:] == ["/bin/sh", "-c", "claude 'say \"hi\"' | tee log"]
    assert {"--unit=lane-x", "--slice=fleet.slice", "MemoryHigh=1G", "MemoryMax=2G", "OOMPolicy=continue"} <= set(words)
    probe = subprocess.run(lane_watch.scope_args("", "", "64M") + ["true"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("no systemd user manager here to hold a scope")
    slug = "memtest%d" % os.getpid()
    set_lanes(env, memory_high='"96M"', memory_max='"128M"')
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", slug, "--name", "M", "--request", "r", "--item", "x|y")
    w = watcher()
    assert w.scopes
    w.stage()
    n = "lane-" + slug
    pid = w.tm("display-message", "-p", "-t", "=" + n + ":", "#{pane_pid}").stdout.strip()
    cg = open("/proc/%s/cgroup" % pid).read().strip().rsplit(":", 1)[-1]
    assert cg.endswith("/fleet.slice/%s.scope" % n), cg
    assert open(lane_watch.CGROUP_ROOT + cg + "/memory.max").read().strip() == str(128 << 20)
    assert w.kill(n)
    r = subprocess.run(["systemctl", "--user", "is-active", n + ".scope"], capture_output=True, text=True)
    assert r.stdout.strip() != "active", "the scope ends with the lane's session"


def test_held_memory_pressure_is_reported_once_per_episode(env, tmp_path, monkeypatch):
    set_lanes(env, pressure_avg60="10")
    psi = tmp_path / "psi"
    monkeypatch.setattr(lane_watch, "PSI", str(psi))
    monkeypatch.setattr(lane_watch, "PRESSURE_HOLD_S", 0.2)
    w = watcher()
    w.lane_memory = lambda: [("lane-big", 5 << 30), ("lane-small", 300 << 20)]

    def at(avg60):
        psi.write_text(
            "some avg10=%.2f avg60=%.2f avg300=1.00 total=9\nfull avg10=0 avg60=0 avg300=0 total=1\n" % (avg60, avg60)
        )
        w.check_pressure()

    at(40)
    assert messages(w, "memory") == [], "one high reading is not yet held"
    time.sleep(0.3)
    at(40)
    (m,) = messages(w, "memory")
    assert "lane-big 5.0G, lane-small 300M" in m["words"] and m["from_lane"] == w.host
    time.sleep(0.3)
    at(35)
    at(8)  # still above half the threshold: the same episode
    assert len(messages(w, "memory")) == 1
    at(2)
    at(30)
    time.sleep(0.3)
    at(30)
    assert len(messages(w, "memory")) == 2, "a new episode after pressure fell away is reported again"


def test_old_containers_no_live_lane_owns_are_reported_once(env, tmp_path, monkeypatch):
    set_lanes(env, container_hours="4")
    old = time.strftime("%Y-%m-%d %H:%M:%S +0000 UTC", time.gmtime(time.time() - 5 * 3600))
    new = time.strftime("%Y-%m-%d %H:%M:%S +0000 UTC", time.gmtime(time.time() - 600))
    home = os.path.join(env["_tmp"], "lanes")
    rows = [
        ("c1", "gtco-pg", old, "", ""),
        ("c2", "a-redis", old, "a", ""),  # labelled by lane a, which runs
        ("c3", "b-stack", old, "", home + "/a/infra"),  # compose project in lane a's folder
        ("c4", "gone-lane-db", old, "zz", ""),  # its lane has no session
        ("c5", "fresh", new, "", ""),
    ]
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text("#!/bin/sh\nprintf '%s'\n" % "".join("\t".join(r) + "\\n" for r in rows))
    (bin_ / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", "%s:%s" % (bin_, os.environ["PATH"]))
    subprocess.run(["tmux", "-L", env["_sock"], "new-session", "-d", "-s", "lane-a", "sleep 60"], check=True)
    w = watcher()
    w.check_containers()
    (m,) = messages(w, "containers")
    assert "gtco-pg (5 h)" in m["words"] and "gone-lane-db" in m["words"]
    assert not any(x in m["words"] for x in ("a-redis", "b-stack", "fresh"))
    w.containers_at = 0
    w.check_containers()
    assert len(messages(w, "containers")) == 1, "a container is reported once"
