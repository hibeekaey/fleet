"""Listing is paid per call: an inbox is listed when it has mail, and a watch starts at yesterday's messages."""

import os
import time

from conftest import run

from fleet import config, coord_watch, lane_watch
from fleet.store import open_store


def counted(st):
    calls, real = [], st.list

    def listing(prefix, children=True, after=""):
        calls.append((prefix, after))
        return real(prefix, children, after)

    st.list = listing
    return calls


def pane(w):
    return w.tm("capture-pane", "-p", "-J", "-t", "=lane-a:").stdout


def test_a_quiet_inbox_is_not_listed_again_until_a_send_marks_it(env, monkeypatch):
    monkeypatch.setattr(lane_watch, "SETTLE_S", 0)
    assert run(env, "ledger", "request", "r", "--name", "R", "--words", "w").returncode == 0
    assert run(env, "ledger", "place", "a", "--name", "A", "--request", "r", "--item", "one").returncode == 0
    assert run(env, "ledger", "send", "a", "first message").returncode == 0
    st = open_store(config.load())
    w = lane_watch.Watcher(config.load(), st)
    calls = counted(st)
    inbox = "lanes/a/inbox/"
    for _ in range(3):
        w.stage()
        time.sleep(0.3)
    first = [c for c in calls if c[0] == inbox]
    w.stage()
    assert first and [c for c in calls if c[0] == inbox] == first
    assert run(env, "ledger", "send", "a", "second message").returncode == 0
    w.stage()
    assert len([c for c in calls if c[0] == inbox]) == len(first) + 1
    assert "second message" in pane(w)
    # a message whose sender never wrote the mark is still found at the next check in any case
    st.write(inbox + "29990101T000000Z-x.json", {"text": "unmarked message"}, 0)
    w.stage()
    assert "unmarked message" not in pane(w)
    monkeypatch.setattr(lane_watch, "INBOX_CHECK_S", 0)
    w.stage()
    assert "unmarked message" in pane(w)


def test_the_coordinator_watch_starts_a_day_before_its_newest_message(env):
    st = open_store(config.load())
    for day in ("20270101", "20270103", "20270104"):
        st.write("messages/%sT010203Z-1-lane.json" % day, {"from_lane": "a", "kind": "question", "words": day}, 0)
    state, out = coord_watch.load_state(os.devnull), []
    coord_watch.scan(st, state, 60, out.append)
    assert len([x for x in out if x.startswith("MSG")]) == 3  # a first run reads everything
    st.write("messages/20270103T235959Z-2-lane.json", {"from_lane": "a", "kind": "question", "words": "late"}, 0)
    calls = counted(st)
    coord_watch.scan(st, state, 60, out.append)
    assert ("messages/", "messages/20270103") in calls and any("late" in x for x in out)


def test_old_messages_are_deleted_and_nothing_else(env, monkeypatch):
    st = open_store(config.load())
    w = lane_watch.Watcher(config.load(), st)
    old, new = "20200101T000000Z-1-", time.strftime("%Y%m%dT%H%M%SZ-1-", time.gmtime())
    keep = ["lanes/a.json", "requests/r.json", "lanes/20200101T000000Z-1-x.json", "messages/" + new + "lane.json"]
    keep += ["lanes/a/inbox/" + new + "c.json", "lanes/a/inbox/" + old + "untyped.json"]
    gone = ["messages/" + old + "lane.json", "lanes/a/inbox/" + old + "c.json"]
    for name in keep + gone:
        st.write(name, {}, 0)
    w.seen = {w.prefix + n for n in gone[1:] + keep[4:5]}
    w.sweep()  # keep_days is 0 by default: nothing goes
    assert set(st.list("", children=False)) == set(keep + gone)
    w.keep_s = 7 * 86400
    w.sweep()
    assert set(st.list("", children=False)) == set(keep)
    assert w.seen == {w.prefix + keep[4]}
