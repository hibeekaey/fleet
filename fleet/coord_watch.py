"""fleet-coord-watch [--poll 60] [--stall 45] [--state FILE] [--once]: a coordinator's watch on every lane.

Run it under the coordinator session's monitor, so each printed line wakes the coordinator, which routes it.
Reads the ledger every --poll seconds and prints one line per new event:
  PROMPT <lane> | prompt text           a lane's pane waits on an interactive prompt nobody will answer (answer it:
                                        fleet-ledger send <lane> "...", or attach to its tmux session)
  MSG <lane> <kind> | words             a lane wrote messages/*-lane.json (question, blocked, stalled, start); the lane
                                        host's watcher writes memory and containers with its host id as the lane
  BLOCKED <lane> | item | verdict       an item turned blocked or says NEED FROM COORDINATOR (again if the verdict changes)
  WAITING <lane> | item | verdict       an open item whose verdict says it waits on the coordinator (again if it changes)
  DONE <lane>                           every item of the lane is done
  CLEARED <lane>                        the lane was cleared
  NOPROGRESS <lane> <min> | open items  running with a todo or doing item and no item change for --stall minutes (once per period)
  READFAIL <n> | error                  the ledger read failed n times in a row (printed at 5 and 30)
The state file (default: coord-watch.json in the state folder) records what was printed, so a restarted watch does
not repeat events; an event is recorded right after it is printed. One run per state file at a time."""

import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import sys
import time

from . import config
from .ledger import awaits_progress
from .store import NotFound, open_store

WAITS = re.compile(
    r"\b(wait(s|ing)?\s+(on|for)\s+(the\s+)?coordinator|needs?\s+(the\s+)?coordinator|coordinator\s+(to|must|should)\s)",
    re.I,
)


def load_state(path):
    try:
        with open(path) as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    if not isinstance(s, dict):
        s = {}
    s.setdefault("msgs", [])
    s.setdefault("blocked", [])
    s.setdefault("lanes", {})
    return s


def save_state(path, s):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, path)


def since(msgs):
    """Where a look starts: a day before the newest message already printed, so one written late is still found."""
    days = sorted(m[:8] for m in msgs if re.match(r"\d{8}T", m))
    if not days:
        return ""
    newest = datetime.datetime.strptime(days[-1], "%Y%m%d") - datetime.timedelta(days=1)
    return "messages/" + newest.strftime("%Y%m%d")


def scan(st, S, stall_s, say, save=lambda: None, t=None):
    """Each event is printed, then recorded in S and saved, so a kill in between repeats it rather than losing it."""
    t = time.time() if t is None else t
    seen = {x.rsplit("/", 1)[-1] for x in S["msgs"]}  # older state files hold full object names
    for name in st.list("messages/", after=since(seen)):
        base = name.rsplit("/", 1)[-1]
        if not base.endswith("-lane.json") or base in seen:
            continue
        try:
            m = st.read(name)[0]
        except NotFound:
            continue
        if m.get("kind") == "prompt":
            say("PROMPT %s | %s" % (m.get("from_lane"), (m.get("words") or "")[:600]))
        else:
            say("MSG %s %s | %s" % (m.get("from_lane"), m.get("kind"), (m.get("words") or "")[:400]))
        S["msgs"].append(base)
        save()
    blk = set(S["blocked"])
    for name in st.list("lanes/"):
        if not name.endswith(".json"):
            continue
        try:
            lane = st.read(name)[0]
        except NotFound:
            continue
        slug, state, items = lane.get("slug"), lane.get("state"), lane.get("items", [])
        for i in items:
            v = i.get("verdict") or ""
            if i.get("status") == "blocked" or "NEED FROM COORDINATOR" in v:
                kind = "BLOCKED"
            elif i.get("status") != "done" and WAITS.search(v):
                kind = "WAITING"
            else:
                continue
            k = "%s|%s|%s" % (slug, i.get("title"), hashlib.sha1(v.encode()).hexdigest()[:10])
            if k not in blk:
                say("%s %s | %s | %s" % (kind, slug, i.get("title"), v[:400]))
                blk.add(k)
                S["blocked"].append(k)
                save()
        L = S["lanes"].setdefault(slug, {})
        dig = hashlib.sha1(json.dumps(items, sort_keys=True).encode()).hexdigest()
        if L.get("dig") != dig:
            L["dig"], L["changed"], L["nudged"] = dig, t, 0
        open_items = [i.get("title") for i in items if i.get("status") != "done"]
        all_done = bool(items) and not open_items
        if all_done and not L.get("done"):
            say("DONE %s" % slug)
        L["done"] = all_done
        if state == "cleared" and L.get("state") not in (None, "cleared"):
            say("CLEARED %s" % slug)
        L["state"] = state
        save()
        quiet = t - L.get("changed", t)
        # NOPROGRESS only for a lane that still has something to do: all-blocked open items wait on someone else.
        if state == "running" and awaits_progress(items) and quiet > stall_s and t - L.get("nudged", 0) > stall_s:
            L["nudged"] = t
            say("NOPROGRESS %s %d | %s" % (slug, quiet // 60, "; ".join(open_items)[:400]))
            save()


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="fleet-coord-watch", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--poll", type=float, default=60)
    ap.add_argument("--stall", type=float, default=45, help="minutes without item change before NOPROGRESS")
    ap.add_argument("--state", default="", help="state file (default: coord-watch.json in the state folder)")
    ap.add_argument("--once", action="store_true", help="one scan, then exit (1 if the read failed)")
    g = ap.parse_args(argv)
    path = os.path.expanduser(g.state) if g.state else os.path.join(config.state_dir(), "coord-watch.json")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock = open(path + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("fleet-coord-watch: another watch holds %s" % path)
    st = open_store(config.load(), readonly=True)
    S = load_state(path)

    def say(line):
        print(line, flush=True)

    fails = 0
    while True:
        try:
            scan(st, S, g.stall * 60, say, lambda: save_state(path, S))
            fails = 0
        except Exception as e:
            fails += 1
            if fails in (5, 30):
                print("READFAIL %d | %r" % (fails, e), flush=True)
            print("read failed:", repr(e), file=sys.stderr, flush=True)
            if g.once:
                sys.exit(1)
        if g.once:
            return
        time.sleep(g.poll)


if __name__ == "__main__":
    main()
