import json
import os

from conftest import run


def test_round_trip(env):
    assert run(env, "ledger", "request", "site", "--name", "Site", "--words", "build it").returncode == 0
    assert (
        run(
            env, "ledger", "place", "web", "--name", "Web", "--request", "site", "--item", "Home page|renders"
        ).returncode
        == 0
    )
    assert run(env, "ledger", "item", "web", "Home page", "--status", "done", "--verdict", "ok").returncode == 0
    lane = json.loads(run(env, "ledger", "lane", "web").stdout)
    assert lane["items"][0]["status"] == "done" and lane["state"] == "queued"
    r = run(env, "ledger", "place", "x", "--name", "X", "--request", "nope")
    assert r.returncode != 0 and "no request nope" in r.stderr
    r = run(env, "ledger", "send", "ghost", "hi")
    assert r.returncode != 0 and "no lane ghost" in r.stderr
    assert "lane web | Web | queued | 1" in run(env, "ledger", "show").stdout


def test_place_is_idempotent(env):
    run(env, "ledger", "request", "site", "--name", "Site", "--words", "w")
    for _ in range(2):
        assert run(env, "ledger", "place", "web", "--name", "Web", "--request", "site", "--item", "A|b").returncode == 0
    assert len(json.loads(run(env, "ledger", "lane", "web").stdout)["items"]) == 1


def test_place_guards(env):
    run(env, "ledger", "request", "one", "--name", "One", "--words", "w")
    run(env, "ledger", "request", "two", "--name", "Two", "--words", "w")
    r = run(env, "ledger", "place", "web", "--name", "Web", "--request", "one", "--item", "A|b", "--item", "A|b")
    assert r.returncode != 0 and "given twice" in r.stderr
    assert run(env, "ledger", "lane", "web").returncode != 0, "a refused place writes no lane"
    assert run(env, "ledger", "place", "web", "--name", "Web", "--request", "one", "--item", "A|b").returncode == 0
    r = run(env, "ledger", "place", "web", "--name", "Web", "--request", "two")
    assert r.returncode == 0, r.stderr
    two = json.load(open(os.path.join(env["_tmp"], "store", "ledger", "requests", "two.json")))
    assert two["lanes"] == ["web"]


def test_first_owner_survives_a_racing_place(env, monkeypatch):
    """Another place creates the lane for request one between our read and our write: the swap keeps theirs and adds ours."""
    from argparse import Namespace

    from fleet import config, ledger, store

    run(env, "ledger", "request", "one", "--name", "One", "--words", "w")
    run(env, "ledger", "request", "two", "--name", "Two", "--words", "w")
    st = store.open_store(config.load())
    real_read, raced = st.read, []

    def read(name):
        if name == "lanes/web.json" and not raced:
            raced.append(1)
            run(env, "ledger", "place", "web", "--name", "Web", "--request", "one", "--item", "A|b")
            raise store.NotFound(name)
        return real_read(name)

    monkeypatch.setattr(st, "read", read)
    ledger.run(Namespace(c="place", lane="web", name="Web", request="two", item=["B|c"]), st)
    lane = json.loads(run(env, "ledger", "lane", "web").stdout)
    assert lane["request"] == "one" and lane["requests"] == ["one", "two"]
    assert [i["title"] for i in lane["items"]] == ["A", "B"]


def test_ask_for_a_missing_item_writes_nothing(env):
    run(env, "ledger", "request", "r", "--name", "R", "--words", "w")
    run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "x|y")
    r = run(env, "ledger", "ask", "a", "stuck", "--item", "nope")
    assert r.returncode != 0 and "no item" in r.stderr
    assert not os.path.exists(os.path.join(env["_tmp"], "store", "ledger", "messages"))
