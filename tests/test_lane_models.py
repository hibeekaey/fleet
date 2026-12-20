"""Per-lane model and effort: place --model/--effort/--role, [lanes.models], the lane command and the map."""

import json
import shlex

import pytest
from conftest import run
from test_package import host_watcher, started

from fleet import config, lane_watch, ledger_map
from fleet.store import open_store

BASE = "claude --model opus --effort medium --permission-mode bypassPermissions"


def write_models(env, text):
    with open(env["FLEET_CONFIG"], "a") as f:
        f.write(text)


def lane(env, s):
    return json.loads(run(env, "ledger", "lane", s).stdout)


def started_cmd(w):
    """The lane command a fake watcher started, without the start prompt it adds at the end."""
    cmd = started(w.calls)[-1][-1]
    return cmd[: cmd.index(" '")]  # the prompt is the first quoted word in these commands


# ---- the command a lane runs ----


@pytest.mark.parametrize(
    "base",
    [BASE, "sh -c 'sleep 600' lane", 'agent --model=$MODEL ~/x; echo "a  b"', "  claude   --effort  low  "],
)
def test_no_model_leaves_the_command_exactly_as_written(base):
    assert lane_watch.lane_command(base) == base
    assert lane_watch.lane_command(base, "", "") == base


def test_values_replace_the_options_or_are_added():
    assert lane_watch.lane_command(BASE, "example-m", "high") == (
        "claude --model example-m --effort high --permission-mode bypassPermissions"
    )
    assert lane_watch.lane_command("claude --model=opus --effort=low -p x", "m-2", "max") == (
        "claude --model m-2 --effort max -p x"
    )
    assert lane_watch.lane_command("codex exec", "example-x", "high") == "codex exec --model example-x --effort high"
    assert lane_watch.lane_command(BASE, "example-m[1m]") == (
        "claude --model 'example-m[1m]' --effort medium --permission-mode bypassPermissions"
    )
    assert shlex.split(lane_watch.lane_command(BASE, "example-m[1m]"))[2] == "example-m[1m]"


def test_an_option_inside_quotes_is_not_an_option():
    cmd = "claude --model opus -p 'say --model x' \"--effort y\"; echo $HOME --model z"
    assert lane_watch.lane_command(cmd, "m", "e") == (
        "claude --model m -p 'say --model x' \"--effort y\" --effort e; echo $HOME --model z"
    ), "only the first command changes, and an added option goes before the ;"
    assert lane_watch.option_value(cmd, "--model") == "opus" and lane_watch.option_value(cmd, "--effort") == ""
    assert lane_watch.lane_command("a --x && b", "m") == "a --x --model m && b"
    assert lane_watch.lane_command("a>log", "m") == "a --model m>log"
    assert lane_watch.lane_command("a 2>log", "m") == "a --model m 2>log"
    assert lane_watch.lane_command("a --model 2>log", "m") == "a --model m 2>log"
    assert lane_watch.lane_command("a\n echo --model old", "m") == "a --model m\n echo --model old"
    assert lane_watch.lane_command("a 'x\ny' --model old", "m") == "a 'x\ny' --model m"
    assert lane_watch.lane_command("a --x -- --model p", "m") == "a --x --model m -- --model p"
    assert lane_watch.lane_command('a "--" --model p', "m") == 'a --model m "--" --model p'


def test_a_bare_option_is_given_the_value():
    assert lane_watch.lane_command("claude --model", "m") == "claude --model m"
    assert lane_watch.lane_command("claude --model --effort low", "m", "high") == "claude --model m --effort high"
    assert lane_watch.option_value("claude --model --effort low", "--model") == ""


# ---- [lanes.models] ----


def test_lane_models_table_loads(env):
    write_models(
        env, '[lanes.models]\nreview = { model = "big-1", effort = "high" }\n[lanes.models.ops]\neffort = "low"\n'
    )
    assert config.load()["lanes"]["models"] == {
        "review": {"model": "big-1", "effort": "high"},
        "ops": {"effort": "low"},
    }


@pytest.mark.parametrize(
    "toml,msg",
    [
        ('[lanes]\nmodels = "x"\n', "lanes.models must be a table"),
        ('[lanes.models]\nQA = { model = "m" }\n', "role 'QA' must be lowercase"),
        ("[lanes.models]\nqa = 'm'\n", "lanes.models.qa must be a table"),
        ('[lanes.models]\nqa = { modle = "m" }\n', "unknown key lanes.models.qa.modle"),
        ('[lanes.models]\nqa = { model = "two words" }\n', "lanes.models.qa.model 'two words' must be one word"),
        ('[lanes.models]\nqa = { effort = "--max" }\n', "not starting with a dash"),
        ("[lanes.models]\nqa = { model = 5 }\n", "lanes.models.qa.model 5 must be one word"),
        ("[lanes.models]\nqa = {}\n", "lanes.models.qa sets neither model nor effort"),
        ('[lanes.models]\nqa = { model = "m\\n" }\n', "lanes.models.qa.model 'm\\n' must be one word"),
        ('[lanes.models]\n"qa\\n" = { model = "m" }\n', "role 'qa\\n' must be lowercase"),
    ],
)
def test_bad_lane_models_are_refused_by_name(env, toml, msg):
    write_models(env, toml.replace("[lanes]\n", ""))  # the fixture's file already opened [lanes]
    with pytest.raises(SystemExit) as e:
        config.load()
    assert msg in str(e.value)


# ---- place ----


def test_place_stores_keeps_and_clears_the_settings(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    r = run(
        env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y", "--model", "m1", "--role", "qa"
    )
    assert r.returncode == 0, r.stderr
    got = lane(env, "a")
    assert got["model"] == "m1" and got["role"] == "qa" and "effort" not in got
    assert run(env, "ledger", "place", "a", "--name", "A", "--request", "r").returncode == 0
    assert lane(env, "a")["model"] == "m1", "a place without the option keeps the lane's value"
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--effort", "high", "--model", "")
    got = lane(env, "a")
    assert "model" not in got and got["effort"] == "high" and got["role"] == "qa"


@pytest.mark.parametrize(
    "opt,val", [("--model", "a b"), ("--effort", "-x"), ("--role", "QA"), ("--model", "m;rm"), ("--model", "m\n")]
)
def test_place_refuses_a_bad_setting_and_writes_nothing(env, opt, val):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", opt, val)
    assert r.returncode != 0 and opt.lstrip("-") in r.stderr
    assert run(env, "ledger", "lane", "a").returncode != 0


def test_a_plain_place_adds_no_setting(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    assert not {"model", "effort", "role", "launched"} & set(lane(env, "a"))


# ---- the watcher ----


def place(env, *opts):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    r = run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y", *opts)
    assert r.returncode == 0, r.stderr


def watcher(env, monkeypatch, base=BASE):
    monkeypatch.setattr(lane_watch, "START_CHECK_S", 0)
    w = host_watcher(env, "vm-one")
    w.cmd = base
    w.stage()
    return w


def test_a_lane_without_settings_runs_the_command_as_written(env, monkeypatch):
    write_models(env, '[lanes.models]\nqa = { model = "m-qa", effort = "low" }\n')
    place(env)
    assert started_cmd(watcher(env, monkeypatch)) == BASE
    assert lane(env, "a")["launched"] == {"model": "opus", "effort": "medium"}


def test_the_lane_value_wins_then_the_role_then_the_command(env, monkeypatch):
    write_models(env, '[lanes.models]\nqa = { model = "m-qa", effort = "low" }\nops = { effort = "max" }\n')
    place(env, "--model", "own-1", "--role", "qa")
    assert started_cmd(watcher(env, monkeypatch)) == BASE.replace("opus", "own-1").replace("medium", "low")
    assert lane(env, "a")["launched"] == {"model": "own-1", "effort": "low"}


def test_a_model_the_shell_fills_in_is_not_recorded(env, monkeypatch):
    place(env, "--effort", "high")
    base = 'claude --model "${MODEL:-opus}" --effort low'
    assert started_cmd(watcher(env, monkeypatch, base)) == base.replace("low", "high")
    assert lane(env, "a")["launched"] == {"model": "", "effort": "high"}


def test_a_role_with_only_an_effort_keeps_the_command_model(env, monkeypatch):
    write_models(env, '[lanes.models]\nops = { effort = "max" }\n')
    place(env, "--role", "ops")
    assert started_cmd(watcher(env, monkeypatch)) == BASE.replace("medium", "max")


def test_a_role_this_machine_does_not_know_leaves_the_command(env, monkeypatch, capfd):
    place(env, "--role", "nobody")
    assert started_cmd(watcher(env, monkeypatch)) == BASE
    assert "role 'nobody' has no row in lanes.models" in capfd.readouterr().err


def test_a_bad_value_written_to_the_ledger_by_hand_is_never_run(env, monkeypatch, tmp_path):
    place(env)
    st = open_store(config.load())
    rec, gen = st.read("lanes/a.json")
    st.write("lanes/a.json", dict(rec, model="x; touch %s/owned" % tmp_path), gen)
    cmd = started_cmd(watcher(env, monkeypatch))
    assert cmd == BASE and "touch" not in cmd


# ---- the map ----


def test_the_map_shows_each_lane_model(env, monkeypatch):
    m = ledger_map.Map(open_store(config.load(), readonly=True), ttl=0)
    place(env, "--model", "own-1", "--effort", "high", "--role", "qa")
    assert "own-1 · high effort · role qa · " in m.page(), "placed, not started yet"
    write_models(env, '[lanes.models]\nqa = { effort = "low" }\n')
    watcher(env, monkeypatch)
    assert "own-1 · high effort · role qa · " in m.page()
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--model", "next-1", "--effort", "")
    assert "own-1 · high effort · role qa · " in m.page(), "a live session shows what it was started with"
    run(env, "ledger", "set", "a", "--state", "cleared")
    assert "next-1 · low effort" not in m.page(True) and "next-1 · role qa · " in m.page(True), "then what is placed"
    live = {"state": "running", "role": "a&b"}
    assert ledger_map.agent(dict(live, launched={"model": "<i>"})) == "&lt;i&gt; · role a&amp;b · "
    assert ledger_map.agent(dict(live, launched={"model": ""}, model="placed")) == "role a&amp;b · "
    assert ledger_map.agent({"launched": "junk", "state": "running"}) == "" and ledger_map.agent({}) == ""
    assert ledger_map.agent({"state": "running", "model": "placed"}) == "", "a session started before launched was kept"


def test_no_regex_is_anchored_with_a_dollar():
    """$ also matches before a final newline, so "x\\n" would pass a check written ^...$; use fullmatch or \\Z."""
    import glob
    import os
    import re

    from conftest import SRC

    hits = [
        "%s:%d" % (os.path.basename(f), n)
        for f in glob.glob(os.path.join(SRC, "fleet", "*.py"))
        for n, line in enumerate(open(f), 1)
        if re.search(r"""re\.(compile|match|search|fullmatch)\(r?["'][^"']*\$["']""", line)
    ]
    assert not hits, hits
