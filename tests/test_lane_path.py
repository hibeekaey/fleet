import os
import subprocess

import pytest
from conftest import SRC, run

from fleet import config, lane_watch


def cfg_with(env, extra):
    with open(env["FLEET_CONFIG"], "a") as f:
        f.write(extra)


def test_lane_path_defaults_to_mise_shims_when_mise_is_there(env):
    assert config.load()["lanes"]["path"] == []
    shims = os.path.join(env["HOME"], ".local", "share", "mise", "shims")
    os.makedirs(shims)
    c = config.load()
    assert c["lanes"]["path"] == [shims]
    assert config.lane_path(c, "/usr/bin:/bin") == shims + ":/usr/bin:/bin"


def test_lane_path_from_the_file_wins_and_is_checked(env, tmp_path):
    os.makedirs(os.path.join(env["HOME"], ".local", "share", "mise", "shims"))
    cfg_with(env, 'path = ["~/tools", "/opt/x/bin"]\ntools = ["gh"]\n')
    c = config.load()
    assert c["lanes"]["path"] == [os.path.join(env["HOME"], "tools"), "/opt/x/bin"]
    assert config.lane_path(c, "/opt/x/bin:/bin").split(":") == [
        os.path.join(env["HOME"], "tools"),
        "/opt/x/bin",
        "/bin",
    ]
    for bad in ('path = ["relative/bin"]\n', 'path = ["/a:/b"]\n', "path = [1]\n", 'path = "/bin"\n'):
        open(env["FLEET_CONFIG"], "w").write(open(env["FLEET_CONFIG"]).read().split("path = [")[0] + bad)
        with pytest.raises(SystemExit):
            config.load()


def test_a_lane_session_gets_lanes_path_first(env, tmp_path):
    tools = tmp_path / "shims"
    tools.mkdir()
    (tools / "fleet-test-tool").write_text("#!/bin/sh\necho found\n")
    (tools / "fleet-test-tool").chmod(0o755)
    cfg_with(env, 'path = ["%s"]\n' % tools)
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    c = config.load()
    w = lane_watch.Watcher(c, lane_watch.open_store(c))
    w.stage()
    out = subprocess.run(
        ["tmux", "-L", env["_sock"], "show-environment", "-t", "lane-a", "PATH"], capture_output=True, text=True
    ).stdout
    assert out.startswith("PATH=%s:" % tools), out
    r = subprocess.run(["sh", "-c", "PATH=%s command -v fleet-test-tool" % out.strip()[5:]], capture_output=True)
    assert r.returncode == 0, "a tool in lanes.path resolves in the lane session"


def test_restarting_the_watcher_never_ends_lane_sessions():
    unit = open(os.path.join(SRC, "systemd", "fleet-lane-watch.service.in")).read()
    assert "\nKillMode=process\n" in unit, "lanes run in a tmux server under this unit; only the watcher may be stopped"
    assert "\nManagedOOMPreference=avoid\n" in unit, "systemd-oomd ends one lane, not the tmux server under every lane"


def test_install_check_fails_when_a_lane_tool_is_missing(tmp_path):
    def check(tools):
        cfg = tmp_path / "fleet.toml"
        cfg.write_text(
            '[store]\nbackend = "local"\npath = "%s"\n[lanes]\ntools = %s\n[install]\nroles = ["lanes"]\n'
            % (tmp_path / "store", tools)
        )
        e = dict(os.environ, HOME=str(tmp_path), XDG_STATE_HOME=str(tmp_path / "state"))
        return subprocess.run(
            ["bash", os.path.join(SRC, "install.sh"), "--check", "--config", str(cfg)],
            capture_output=True,
            text=True,
            env=e,
        )

    r = check('["sh", "fleet-no-such-tool"]')
    assert r.returncode != 0 and "lanes.tools has fleet-no-such-tool" in r.stderr + r.stdout
    assert "lanes.tools has sh" not in r.stderr + r.stdout
    assert "lanes.tools has" not in (lambda r: r.stderr + r.stdout)(check('["sh"]'))
