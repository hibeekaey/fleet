import os
import subprocess
import sys

import pytest

SRC = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A local-folder ledger, a temp HOME and state folder, and a private tmux socket."""
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "fleet.toml"
    sock = "fleet-test-%d" % os.getpid()
    cfg.write_text(
        '[store]\nbackend = "local"\npath = "%s"\n[lanes]\nhome = "%s"\ncommand = "sh -c \'sleep 600\' lane"\n'
        'poll_seconds = 0.2\ntmux_socket = "%s"\nmemory_high = ""\nmemory_max = ""\npressure_avg60 = 0\ncontainer_hours = 0\n'
        % (tmp_path / "store", tmp_path / "lanes", sock)
    )
    e = dict(
        os.environ,
        HOME=str(home),
        FLEET_CONFIG=str(cfg),
        XDG_STATE_HOME=str(tmp_path / "state"),
        PYTHONPATH=SRC,
        FLEET_LANE_SETTLE_S="1",
        FLEET_ENTER_CHECK_S="0.05",
        FLEET_LANE_RETRY_S="3",
        FLEET_COORDINATOR="test",
    )
    for k in ("TMUX", "FLEET_BUCKET", "FLEET_LEDGER_PREFIX", "FLEET_CREDENTIALS", "FLEET_STORE_BACKEND"):
        e.pop(k, None)
    for k, v in e.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TMUX", raising=False)
    e["_sock"], e["_tmp"] = sock, str(tmp_path)
    yield e
    subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)


def run(e, mod, *args, **kw):
    env = {k: v for k, v in e.items() if not k.startswith("_")}
    return subprocess.run([sys.executable, "-m", "fleet." + mod, *args], env=env, capture_output=True, text=True, **kw)


def popen(e, mod, *args):
    env = {k: v for k, v in e.items() if not k.startswith("_")}
    return subprocess.Popen(
        [sys.executable, "-m", "fleet." + mod, *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
