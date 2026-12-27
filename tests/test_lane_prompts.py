"""Lanes never sit on a prompt: the guard refuses dialogs in a lane, the watcher reports a prompt it sees."""

import json
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from conftest import SRC, run

from fleet.claude_hook_setup import HOOK_TIMEOUT

ASK = (
    "  Do you prefer tea or coffee?\n  ❯ 1. Tea\n    2. Coffee\n    3. Type something else\n"
    "  ↑/↓ to navigate · ←/→ to switch · enter to select · esc to cancel\n"
)
TRUST = (
    "─" * 40 + "\n Trust this folder?\n /x\n Files here can run code without asking. Learn more\n"
    " ❯ No, exit\n   Yes, I trust this folder\n enter to confirm · esc to cancel\n"
)
IDLE = (
    "● Done.\n✻ Churned for 8s\n"
    + "─" * 40
    + "\n❯ \n"
    + "─" * 40
    + "\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
)


def guard(event, *args, env=None, before=None):
    return subprocess.run(
        [sys.executable, "-m", "fleet.lane_guard", *args],
        input=event if isinstance(event, str) else json.dumps(event),
        capture_output=True,
        text=True,
        env=env or dict(os.environ, PYTHONPATH=SRC),
        preexec_fn=before,
    )


def test_guard_refuses_dialogs_in_a_lane_only(tmp_path):
    home = tmp_path / "lanes"
    (home / "a" / "sub").mkdir(parents=True)
    for tool in ("AskUserQuestion", "EnterPlanMode"):
        r = guard({"cwd": str(home / "a" / "sub"), "tool_name": tool}, "--home", str(home))
        assert r.returncode == 2 and "fleet-ledger ask a" in r.stderr, (tool, r.stderr)
    assert guard({"cwd": str(home / "a"), "tool_name": "Bash"}, "--home", str(home)).returncode == 0
    assert guard({"cwd": str(home), "tool_name": "AskUserQuestion"}, "--home", str(home)).returncode == 0
    assert guard({"cwd": str(tmp_path), "tool_name": "AskUserQuestion"}, "--home", str(home)).returncode == 0
    assert (
        guard({"cwd": str(tmp_path) + "/lanes-other", "tool_name": "AskUserQuestion"}, "--home", str(home)).returncode
        == 0
    )
    assert guard("{not json", "--home", str(home)).returncode == 0, "a broken event never blocks"


def close_stderr():
    os.close(2)


@pytest.mark.parametrize(
    "before",
    [
        None,
        lambda: signal.signal(signal.SIGALRM, signal.SIG_IGN),
        lambda: signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGALRM]),
        close_stderr,
    ],
    ids=["plain", "alarm ignored", "alarm blocked", "stderr closed"],
)
def test_guard_refuses_a_command_it_cannot_check_before_the_hook_limit(tmp_path, before):
    """Claude Code lets a call through when its hook times out, so the guard must answer first."""
    (tmp_path / "lanes" / "blue").mkdir(parents=True)
    command = "(" * 60000 + "true" + ")" * 60000
    event = {"cwd": str(tmp_path / "lanes" / "blue"), "tool_name": "Bash", "tool_input": {"command": command}}
    start = time.monotonic()
    r = guard(event, "--home", str(tmp_path / "lanes"), before=before)
    assert (r.returncode, time.monotonic() - start < HOOK_TIMEOUT) == (2, True)
    assert ("could not be checked" in r.stderr and "blue" in r.stderr) != (before is close_stderr)


def test_guard_reads_lanes_home_from_the_config_and_fails_open(env, tmp_path):
    e = {k: v for k, v in env.items() if not k.startswith("_")}
    lane_dir = os.path.join(env["_tmp"], "lanes", "b")
    assert guard({"cwd": lane_dir, "tool_name": "AskUserQuestion"}, env=e).returncode == 2
    bad = tmp_path / "bad.toml"
    bad.write_text("[lanes\n")
    r = guard({"cwd": lane_dir, "tool_name": "AskUserQuestion"}, env=dict(e, FLEET_CONFIG=str(bad)))
    assert r.returncode == 0, "an unreadable config never blocks"


def test_hook_setup_adds_and_removes_the_guard_without_touching_the_coordinator_hook(tmp_path):
    p = tmp_path / "settings.json"

    def go(*a):
        r = subprocess.run(
            [sys.executable, "-m", "fleet.claude_hook_setup", "--settings", str(p), *a],
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=SRC),
        )
        return r.stdout.strip()

    assert go("--command", "/b/fleet-coord-hook", "--add") == "changed"
    coord_only = json.loads(p.read_text())
    assert go("--hook", "guard", "--command", "/b/fleet-lane-guard --home /l", "--add") == "changed"
    s = json.loads(p.read_text())
    assert s["hooks"]["PreToolUse"] == [
        {
            "matcher": "AskUserQuestion|EnterPlanMode|Bash|Monitor",
            "hooks": [{"type": "command", "command": "/b/fleet-lane-guard --home /l", "timeout": 10}],
        }
    ]
    assert s["hooks"]["UserPromptSubmit"] == coord_only["hooks"]["UserPromptSubmit"]
    assert go("--hook", "guard", "--command", "/b/fleet-lane-guard --home /l", "--add") == "unchanged"
    assert go("--hook", "guard", "--command", "/b/fleet-lane-guard --home /l", "--remove") == "changed"
    assert json.loads(p.read_text()) == coord_only
    old = dict(coord_only, hooks=dict(coord_only["hooks"], PreToolUse=[dict(s["hooks"]["PreToolUse"][0])]))
    old["hooks"]["PreToolUse"][0]["matcher"] = "AskUserQuestion|EnterPlanMode"  # installed before shell commands
    p.write_text(json.dumps(old))
    assert go("--hook", "guard", "--command", "/b/fleet-lane-guard --home /l", "--add") == "changed"
    assert json.loads(p.read_text())["hooks"]["PreToolUse"] == s["hooks"]["PreToolUse"], "a reinstall widens it"


def test_prompt_text_finds_dialogs_at_the_bottom_only():
    from fleet.lane_watch import prompt_text

    assert "tea or coffee" in prompt_text(ASK) and "Trust this folder" in prompt_text(TRUST)
    assert prompt_text("Continue? [y/N] ")
    assert prompt_text(IDLE) == ""
    assert guard_free("● Bash(apt-get install x)\n  Do you want to continue? [Y/n] Abort.\n" + IDLE)
    assert guard_free("● Shall I force-push? Do you want to proceed? (y/n) I asked the coordinator.\n" + IDLE)
    assert prompt_text("the docs say: press Enter to continue\n" + "output\n" * 12 + IDLE) == "", "only the bottom"


def test_a_busy_session_showing_prompt_words_is_not_a_prompt():
    busy = (
        "● Bash(fleet-ledger ask a 'Do you want to proceed? (y/n)')\n  enter to confirm · esc to cancel\n"
        "✻ Working… (12s · esc to interrupt)\n"
    )
    assert guard_free(busy), "a pane whose footer says esc to interrupt is working, not waiting"
    assert guard_free(ASK.replace("esc to cancel", "esc to cancel\n✻ Thinking… (esc to interrupt)"))


def guard_free(text):
    from fleet.lane_watch import prompt_text

    return prompt_text(text) == ""


def pane(text, activity):
    def tm(*a, **k):
        if a[0] == "capture-pane":
            return SimpleNamespace(returncode=0, stdout=text[0], stderr="")
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout=str(activity), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return tm


def prompt_msgs(env):
    d = os.path.join(env["_tmp"], "store", "ledger", "messages")
    out = []
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        m = json.load(open(os.path.join(d, f)))
        if m.get("kind") == "prompt":
            out.append(m)
    return out


def test_watcher_reports_each_prompt_once_and_never_nudges_into_it(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    text = [ASK]
    typed = []

    def watcher():
        w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
        w.stall_s, w.started_at = 60, time.time() - 3600
        base = pane(text, int(time.time()) - 600)

        def tm(*a, **k):
            if a[0] == "send-keys":
                typed.append(a)
            return base(*a, **k)

        w.tm, w.deliver = tm, (lambda slug: False)
        return w

    w = watcher()
    w.stage()
    w.stage()
    watcher().stage()  # a restarted watcher does not report it again
    msgs = prompt_msgs(env)
    assert len(msgs) == 1 and msgs[0]["from_lane"] == "a" and "tea or coffee" in msgs[0]["words"]
    assert typed == [], "no status check is typed into a dialog"
    text[0] = TRUST
    w.stage()
    assert len(prompt_msgs(env)) == 2, "a different prompt is reported"
    text[0] = IDLE
    w.stage()
    assert len(prompt_msgs(env)) == 2 and len(typed) == 2, "the prompt is gone: the stall check goes in again"
    text[0] = TRUST
    w.stage()
    assert len(prompt_msgs(env)) == 3, "the same prompt coming back is a new one"
    r = run(env, "coord_watch", "--once")
    assert r.stdout.count("PROMPT a | ") == 3 and "Trust this folder" in r.stdout and "MSG a prompt" not in r.stdout


def test_a_busy_pane_is_not_a_prompt(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.tm, w.deliver = pane([ASK], int(time.time())), (lambda slug: False)
    w.stage()
    assert prompt_msgs(env) == [], "a pane that just printed is still working"


def test_a_real_lane_waiting_at_a_shell_prompt_is_reported(env, monkeypatch):
    from fleet import config, lane_watch

    monkeypatch.setenv("FLEET_LANE_CMD", "sh -c 'printf \"Continue? [y/N] \"; read x; clear; echo working; sleep 600'")
    monkeypatch.setattr(lane_watch, "PROMPT_QUIET_S", 1)
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    cfg = config.load()
    w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
    w.stage()  # starts lane-a in the test's tmux server
    deadline = time.time() + 15
    while not prompt_msgs(env) and time.time() < deadline:
        time.sleep(0.5)
        w.stage()
    msgs = prompt_msgs(env)
    assert len(msgs) == 1 and "Continue? [y/N]" in msgs[0]["words"]
    subprocess.run(["tmux", "-L", env["_sock"], "send-keys", "-t", "=lane-a:", "y", "Enter"], check=True)
    time.sleep(2)
    w.stage()
    assert "a" not in w.prompts and len(prompt_msgs(env)) == 1


def test_default_prompt_tells_a_lane_to_ask_only_through_the_ledger():
    from fleet import config

    p = config.DEFAULT_PROMPT.format(lane_name="L", lane_slug="x", request_name="R", request_words="W")
    assert "Ask only through `fleet-ledger ask`" in p and "AskUserQuestion" in p and "plan mode" in p


def test_readme_says_lanes_ask_only_through_the_ledger():
    readme = open(os.path.join(SRC, "README.md")).read()
    assert "fleet-lane-guard" in readme and "only through `fleet-ledger ask`" in readme


def test_a_done_when_may_hold_a_pipe(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|prints PROMPT <lane> | text")
    d = json.loads(run(env, "ledger", "lane", "a").stdout)
    assert d["items"][0]["done_when"] == "prints PROMPT <lane> | text"


RULE_LINE = "\x1b[38;5;244m" + "─" * 40 + "\x1b[39m"
FOOT = "  \x1b[38;5;211m⏵⏵ bypass permissions on\x1b[39m (shift+tab to cycle)"
EMPTY_BOX = '● Done.\n%s\n\x1b[39m❯\u00a0\x1b[2mTry "create a util logging.py"\x1b[0m\n%s\n%s\n' % (
    RULE_LINE,
    RULE_LINE,
    FOOT,
)


def typed_box(text):
    return "● Done.\n%s\n\x1b[39m❯\u00a0%s\n%s\n%s\n" % (RULE_LINE, text, RULE_LINE, FOOT)


def test_input_text_tells_unsent_text_from_the_empty_box_hint():
    from fleet.lane_watch import input_text, prompt_text

    assert input_text(EMPTY_BOX) == "" and prompt_text(EMPTY_BOX) == ""
    assert input_text(typed_box("Status check from the coordinator")) == "Status check from the coordinator"
    assert input_text("plain shell output\n$ ") == ""
    stall = "Status check from the coordinator: you have been quiet for 30 minutes with open items. Say what you"
    wrapped = (
        "● Done.\n%s\n\x1b[39m❯\u00a0%s\n  are waiting on; if a tool or verifier run has hung, stop it\n"
        "  and run it again.\n%s\n%s\n  ● main\n  ◯ general-purpose (+1) running\n"
        % (RULE_LINE, stall[:76], RULE_LINE, FOOT)
    )
    got = input_text(wrapped)
    assert got.startswith("Status check") and got.endswith("run it again."), "wrapped input under a task panel"
    dialog = "%s\n\n\x1b[39m❯ 1. Yes\n  2. No\n  enter to confirm · esc to cancel\n" % RULE_LINE
    assert input_text(dialog) == "", "a dialog's option line is not input: no rule closes it"


def scripted(panes, sent):
    """A tmux stand-in: each capture-pane returns the next pane in panes (the last one repeats)."""

    def tm(*a, **k):
        if a[0] == "send-keys":
            sent.append(a[-1])
        if a[0] == "capture-pane":
            assert "-e" in a, "without escapes the empty box's dim hint reads as typed text"
            return SimpleNamespace(returncode=0, stdout=panes.pop(0) if len(panes) > 1 else panes[0], stderr="")
        if a[0] == "display-message":
            return SimpleNamespace(returncode=0, stdout=str(int(time.time()) - 600), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return tm


def a_lane(env):
    from fleet import config, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    cfg = config.load()
    return lane_watch.Watcher(cfg, lane_watch.open_store(cfg))


def test_an_enter_that_did_not_register_is_sent_again(env):
    w = a_lane(env)
    sent = []
    w.tm = scripted([typed_box("Message from the coordinator: go"), EMPTY_BOX], sent)
    assert w.enter("=lane-a:").returncode == 0
    assert sent == ["Enter", "Enter"], "the text stayed in the box, so the Enter went again, once"
    sent.clear()
    w.tm = scripted([typed_box("go") + "✻ Working… (esc to interrupt)\n"], sent)
    w.enter("=lane-a:")
    assert sent == ["Enter"], "a working session took the text (a queued message is not unsent)"
    sent.clear()
    w.tm = scripted([typed_box("go")], sent)
    w.enter("=lane-a:")
    assert sent == ["Enter"] * 3, "never more than three Enters"


def test_the_stall_check_and_a_delivery_confirm_their_enter(env):
    w = a_lane(env)
    w.stall_s, w.started_at = 60, time.time() - 3600
    sent = []
    w.tm = scripted([typed_box("Status check"), EMPTY_BOX], sent)
    w.stall("a", "lane-a", int(time.time()) - 600)
    assert sent[1:] == ["Enter", "Enter"]
    run(env, "ledger", "send", "a", "hello")
    sent.clear()
    w.tm = scripted([typed_box("Message from the coordinator: hello"), EMPTY_BOX], sent)
    assert w.deliver("a")
    assert sent[1:] == ["Enter", "Enter"]


def test_idle_lane_with_unsent_text_is_reported_as_a_prompt(env):
    w = a_lane(env)
    w.deliver = lambda slug: False
    sent = []
    w.tm = scripted([typed_box("Status check from the coordinator: quiet for 30 minutes")], sent)
    w.stage()
    w.stage()
    msgs = prompt_msgs(env)
    assert len(msgs) == 1 and "Unsent text in the input box" in msgs[0]["words"]
    assert "quiet for 30 minutes" in msgs[0]["words"]
    w.tm = scripted([typed_box("queued") + "✻ Working… (esc to interrupt)\n"], sent)
    w.stage()
    assert len(prompt_msgs(env)) == 1, "a working session with a queued message waits on nothing"


def test_a_lane_whose_open_items_are_all_blocked_gets_no_stall_check_or_noprogress(env, tmp_path):
    # It waits on someone else: each typed check was screen output that kept an idle-stopping host awake (22 Dec 2026).
    from fleet import config, coord_watch, lane_watch

    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    run(env, "ledger", "set", "a", "--state", "running")
    run(env, "ledger", "item", "a", "x", "--status", "blocked", "--verdict", "waits on the coordinator")
    cfg = config.load()
    typed = []

    def watcher():
        w = lane_watch.Watcher(cfg, lane_watch.open_store(cfg))
        w.stall_s, w.started_at = 60, time.time() - 3600
        base = pane([IDLE], int(time.time()) - 600)

        def tm(*a, **k):
            if a[0] == "send-keys":
                typed.append(a)
            return base(*a, **k)

        w.tm, w.deliver = tm, (lambda slug: False)
        return w

    st = coord_watch.open_store(cfg, readonly=True)
    S, out = coord_watch.load_state(str(tmp_path / "none.json")), []
    t = time.time()
    watcher().stage()
    for dt in (0, 90, 200):
        coord_watch.scan(st, S, 60, out.append, t=t + dt)
    noprogress = [o for o in out if o.startswith("NOPROGRESS")]
    assert typed == [] and noprogress == [], "all-blocked: no status check typed in, no NOPROGRESS"
    assert any(o.startswith("BLOCKED a | x") for o in out), "the block itself is still reported"

    run(env, "ledger", "item", "a", "x", "--status", "doing")
    watcher().stage()
    for dt in (300, 400):
        coord_watch.scan(st, S, 60, out.append, t=t + dt)
    assert typed, "a doing item: the stall check goes in again"
    assert [o for o in out if o.startswith("NOPROGRESS")] == ["NOPROGRESS a 1 | x"], "a doing item: NOPROGRESS again"
