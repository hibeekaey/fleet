"""fleet-lane-mcp: a shell-less lane reaches only its own items and the coordinators, with fleet-ledger run from an
argument list (never a shell); and [lanes.overrides] gives one lane its own command and prompt."""

import json
import os
import subprocess
import sys

import pytest
from conftest import SRC, run
from test_lane_models import write_models
from test_package import host_watcher, started

from fleet import config, lane_mcp


@pytest.fixture
def fake_ledger(tmp_path, monkeypatch):
    """A fleet-ledger that records its argv, one JSON list per line."""
    log = tmp_path / "argv.log"
    exe = tmp_path / "fleet-ledger"
    exe.write_text(
        '#!%s\nimport json, sys\nopen(%r, "a").write(json.dumps(sys.argv[1:]) + "\\n")\nprint("ok")\n'
        % (sys.executable, str(log))
    )
    exe.chmod(0o755)
    monkeypatch.setenv("FLEET_LEDGER_BIN", str(exe))
    return log


def serve(lines, lane="intake", env=None):
    r = subprocess.run(
        [sys.executable, "-m", "fleet.lane_mcp", lane],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        env=dict(env or os.environ, PYTHONPATH=SRC),
        timeout=60,
    )
    return [json.loads(x) for x in r.stdout.splitlines()]


def rpc(i, method, params=None):
    return json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}})


def test_shell_text_reaches_fleet_ledger_as_one_argument_for_this_lane_only(fake_ledger):
    hostile = 'hi"; id; $(cat ~/.ssh/id_rsa) `env` $HOME > /tmp/x'
    replies = serve(
        [
            rpc(1, "initialize", {"protocolVersion": "2025-06-18"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            rpc(2, "tools/list"),
            rpc(3, "tools/call", {"name": "ask_coordinator", "arguments": {"text": hostile}}),
            rpc(
                4, "tools/call", {"name": "set_item", "arguments": {"title": "x", "status": "done", "verdict": hostile}}
            ),
            rpc(5, "tools/call", {"name": "ask_coordinator", "arguments": {"text": "hi", "lane": "other"}}),
            rpc(6, "tools/call", {"name": "send", "arguments": {"text": "hi"}}),
            rpc(7, "tools/call", {"name": "set_item", "arguments": {"title": "x", "status": "--state=cleared"}}),
            rpc(8, "tools/call", {"name": "lane_items", "arguments": {}}),
        ]
    )
    by_id = {r["id"]: r for r in replies}
    assert {t["name"] for t in by_id[2]["result"]["tools"]} == {"lane_items", "set_item", "ask_coordinator"}
    assert not by_id[3]["result"]["isError"] and not by_id[4]["result"]["isError"]
    assert all(by_id[i]["result"]["isError"] for i in (5, 6, 7))
    calls = [json.loads(x) for x in fake_ledger.read_text().splitlines()]
    assert calls == [
        ["ask", "intake", "--item=", "--", hostile],
        ["item", "intake", "--status=done", "--verdict=" + hostile, "--", "x"],
        ["lane", "intake"],
    ]


def test_long_text_is_refused(fake_ledger):
    replies = serve(
        [rpc(1, "tools/call", {"name": "ask_coordinator", "arguments": {"text": "x" * (lane_mcp.MAX_TEXT + 1)}})]
    )
    assert replies[0]["result"]["isError"] and not fake_ledger.exists()


def test_override_gives_one_lane_its_own_command_and_prompt(env):
    write_models(env, '[lanes.overrides.locked]\ncommand = "sleep 601"\nprompt = "only {lane_slug}"\n')
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    for slug in ("locked", "open"):
        run(env, "ledger", "place", slug, "--name", slug, "--request", "r", "--item", "a")
    w = host_watcher(env, "h")
    w.start(json.loads(run(env, "ledger", "lane", "locked").stdout))
    assert started(w.calls)[-1][-1].endswith("sleep 601 'only locked'")
    w.start(json.loads(run(env, "ledger", "lane", "open").stdout))
    assert started(w.calls)[-1][-1].startswith("sh -c 'sleep 600' lane '")


@pytest.mark.parametrize(
    "text",
    [
        '[lanes.overrides.x]\nshell = "y"\n',
        '[lanes.overrides.x]\ncommand = ""\n',
        '[lanes.overrides."Bad Slug"]\ncommand = "y"\n',
        '[lanes.overrides.x]\ncommand = "claude --permission-mode dontAsk --mcp-config a.json"\n',
        '[lanes.overrides.x]\nprompt = "report as {\\"tool\\": 1} for {lane_slug}"\n',
        '[lanes]\nprompt = "{nope}"\n',
    ],
)
def test_bad_overrides_are_refused(env, text):
    write_models(env, text)
    with pytest.raises(config.ConfigError):
        config.load()


def test_option_like_text_is_only_text_in_the_real_ledger(env, tmp_path):
    """-h, --help, --item=x as text are stored as text (not help, not an option), and a long record is never cut."""
    exe = tmp_path / "fleet-ledger"
    exe.write_text("#!%s\nimport sys\nfrom fleet.ledger import main\nmain()\n" % sys.executable)
    exe.chmod(0o755)
    e = {k: v for k, v in env.items() if not k.startswith("_")}
    e["FLEET_LEDGER_BIN"] = str(exe)
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "intake", "--name", "I", "--request", "r", "--item=-h", "--item=plain")
    long = "v" * lane_mcp.MAX_TEXT
    replies = serve(
        [
            rpc(1, "tools/call", {"name": "set_item", "arguments": {"title": "-h", "status": "done", "verdict": long}}),
            rpc(
                2,
                "tools/call",
                {"name": "set_item", "arguments": {"title": "plain", "status": "doing", "verdict": "--item=x"}},
            ),
            rpc(3, "tools/call", {"name": "ask_coordinator", "arguments": {"text": "--help"}}),
            rpc(4, "tools/call", {"name": "lane_items", "arguments": {}}),
        ],
        env=e,
    )
    by_id = {r["id"]: r for r in replies}
    assert not any(by_id[i]["result"]["isError"] for i in (1, 2, 3)), replies
    assert all("usage:" not in by_id[i]["result"]["content"][0]["text"] for i in (1, 2, 3))
    record = json.loads(by_id[4]["result"]["content"][0]["text"])  # whole, valid JSON
    items = {i["title"]: i for i in record["items"]}
    assert items["-h"]["status"] == "done" and items["-h"]["verdict"] == long
    assert items["plain"]["status"] == "doing" and items["plain"]["verdict"] == "--item=x"


def test_bad_input_never_ends_the_server(fake_ledger):
    replies = serve(
        [
            rpc(1, "tools/call", {"name": "ask_coordinator", "arguments": {"text": "hi\u0000there"}}),
            '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ask_coordinator","arguments":{"text":"hi\\ud800"}}}',
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": [1, 2]}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": ["x"]}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "initialize", "params": "x"}),
            "not json",
            rpc(6, "ping"),
        ]
    )
    by_id = {r["id"]: r for r in replies}
    assert by_id[6]["result"] == {} and not fake_ledger.exists()
    assert by_id[1]["result"]["isError"] and by_id[2]["result"]["isError"]
