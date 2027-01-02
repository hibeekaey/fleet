"""fleet-ledger: the file ledger (requests, lanes, items, messages).
  say TEXT [--reading R]                      log a coordinator message
  request SLUG --name N --words W             add a request
  place LANE --name N --request SLUG [--item "title|done when"]... [--model M] [--effort E] [--role R]
                                              place or extend a lane; a lane that
                                              already has items is sent the new ones as a message (with the
                                              request's name and words when they come from another request);
                                              a title already in the lane with another done-when is refused.
                                              --model and --effort are the lane's own agent settings, --role names
                                              its row in the lane host's [lanes.models]; each is stored on the lane,
                                              kept when left out, cleared with "", and used from the lane's next start.
                                              New items wake an idle or cleared lane (state queued); a place with
                                              none leaves it idle or cleared and says so
  send LANE TEXT                              message to a running lane (inbox)
  set LANE [--state queued|running|idle|cleared] [--host ID]   change a lane's state, or move it to machine ID by hand;
                                              cleared ends the lane's session within a watcher poll
  show                                        requests, lanes, state
  lane LANE                                   print one lane record as JSON
  item LANE TITLE --status todo|doing|done|blocked [--verdict V]   update an item
  ask LANE TEXT [--item TITLE]                message the coordinators from a lane; with --item the item is marked blocked
Writes use compare-and-swap; nothing in the ledger is deleted by this tool."""

import argparse
import json
import os
import re
import secrets
import sys
import time

from . import config
from .store import Conflict, NotFound, now, open_store, update

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def slug(s):
    if not SLUG.fullmatch(s):
        raise argparse.ArgumentTypeError("%r is not a slug (lowercase letters, digits, dashes)" % s)
    return s


def role(s):
    if s and config.role_error(s):
        raise argparse.ArgumentTypeError(config.role_error(s))
    return s


def model_value(key):
    def check(s):
        if s and config.value_error(key, s):
            raise argparse.ArgumentTypeError(config.value_error(key, s))
        return s

    return check


def parser():
    a = argparse.ArgumentParser(
        prog="fleet-ledger", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sp = a.add_subparsers(dest="c", required=True)
    x = sp.add_parser("say")
    x.add_argument("text")
    x.add_argument("--reading", default="")
    x = sp.add_parser("request")
    x.add_argument("slug", type=slug)
    x.add_argument("--name", required=True)
    x.add_argument("--words", required=True)
    x = sp.add_parser("place")
    x.add_argument("lane", type=slug)
    x.add_argument("--name", required=True)
    x.add_argument("--request", required=True, type=slug)
    x.add_argument("--item", action="append", default=[])
    x.add_argument("--model", type=model_value("model"))
    x.add_argument("--effort", type=model_value("effort"))
    x.add_argument("--role", type=role)
    x = sp.add_parser("send")
    x.add_argument("lane", type=slug)
    x.add_argument("text")
    x = sp.add_parser("set")
    x.add_argument("lane", type=slug)
    x.add_argument("--state", choices=["queued", "running", "idle", "cleared"])
    x.add_argument("--host")
    sp.add_parser("show")
    x = sp.add_parser("lane")
    x.add_argument("lane", type=slug)
    x = sp.add_parser("item")
    x.add_argument("lane", type=slug)
    x.add_argument("title")
    x.add_argument("--status", required=True, choices=["todo", "doing", "done", "blocked"])
    x.add_argument("--verdict", default="")
    x = sp.add_parser("ask")
    x.add_argument("lane", type=slug)
    x.add_argument("text")
    x.add_argument("--item", default="")
    return a


def awaits_progress(items):
    """Whether a lane's items still expect it to act: any item that is neither done nor blocked. A lane whose open items
    are all blocked is waiting on someone else, so the watchers neither type a stall check into it nor report NOPROGRESS
    (each check is screen output that kept an idle-stopping host awake, 22 Dec 2026). A message still wakes it."""
    return any(i.get("status") not in ("done", "blocked") for i in items)


def post(st, slug, w, text):
    """Write the message, then mark the lane record: its watcher lists an inbox only when that mark changed."""
    s = stamp()
    st.write("lanes/%s/inbox/%s-%s.json" % (slug, s, w), {"at": now(), "from": w, "text": text}, 0)
    update(st, "lanes/%s.json" % slug, lambda c: dict(c, mail=s))


def stamp():
    """A time-ordered, unique object name stem: two writes in one second never collide and sort in order."""
    t = time.time()
    return "%s-%06d-%s" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t)), int(t % 1 * 1e6), secrets.token_hex(2))


def who():
    return (
        os.environ.get("FLEET_COORDINATOR")
        or os.environ.get("CLAUDE_CODE_SESSION_ID", "")[:8]
        or "ssh-%d" % os.getppid()
    )


def set_item(g_lane, title, status, verdict):
    def f(c):
        for i in c["items"]:
            if i["title"] == title:
                i["status"] = status
                i["verdict"] = verdict or i["verdict"]
                break
        else:
            sys.exit("fleet-ledger: no item %r in lane %s" % (title, g_lane))
        c["last_active"] = now()
        return c

    return f


def run(g, st):
    w = who()
    if g.c == "say":
        st.write(
            "messages/%s-%s.json" % (stamp(), w),
            {"at": now(), "coordinator": w, "words": g.text, "reading": g.reading},
            0,
        )
    elif g.c == "request":
        try:
            st.write(
                "requests/%s.json" % g.slug,
                {"slug": g.slug, "name": g.name, "words": g.words, "lanes": [], "created": now(), "coordinator": w},
                0,
            )
        except Conflict:
            sys.exit("fleet-ledger: request %s exists" % g.slug)
    elif g.c == "place":
        try:
            req = st.read("requests/%s.json" % g.request)[0]
        except NotFound:
            sys.exit("fleet-ledger: no request %s; add it with `fleet-ledger request` first" % g.request)
        items = []
        for t in g.item:
            title, _, done_when = (x.strip() for x in t.partition("|"))  # a done-when may hold | itself
            if not title:
                sys.exit("fleet-ledger: an item needs a title before the |")
            if any(i["title"] == title for i in items):
                sys.exit("fleet-ledger: item title %r is given twice; titles in a lane must be unique" % title)
            items.append({"title": title, "done_when": done_when, "status": "todo", "verdict": ""})

        def f(c):
            c = c or {
                "slug": g.lane,
                "name": g.name,
                "request": g.request,
                "state": "queued",
                "items": [],
                "created": now(),
                "last_active": now(),
                "session": "",
            }
            have = {i["title"]: i for i in c["items"]}
            for i in items:
                if i["title"] in have and have[i["title"]].get("request", c.get("request")) != g.request:
                    sys.exit(
                        "fleet-ledger: lane %s already has an item titled %r from request %s; titles in a lane must be unique"
                        % (g.lane, i["title"], have[i["title"]].get("request", c.get("request")))
                    )
                if i["title"] in have and have[i["title"]].get("done_when", "") != i["done_when"]:
                    sys.exit(
                        "fleet-ledger: lane %s already has an item titled %r with another done-when; titles in a lane must be unique"
                        % (g.lane, i["title"])
                    )
            new = [dict(i) for i in items if i["title"] not in have]
            if g.request != c.get("request"):
                c["requests"] = sorted(set(c.get("requests", [c.get("request")]) + [g.request]))
            for i in new:
                if g.request != c.get("request"):
                    i["request"] = g.request
                if c["items"] or g.request != c.get("request"):
                    i["notify"] = True  # cleared once the lane has been sent the item
            c["items"] += new
            for k in config.MODEL_KEYS + ("role",):
                v = getattr(g, k, None)  # None: not given, so the lane keeps what it has
                if v:
                    c[k] = v
                elif v is not None:
                    c.pop(k, None)
            kept.clear()
            if c["state"] in ("idle", "cleared"):
                if new or any(i.get("notify") for i in c["items"]):  # items not yet sent to the lane are work too
                    c["state"] = "queued"
                else:  # settings alone (--role, --model, --effort) give a finished lane no work to start for
                    kept.append(c["state"])
            c["last_active"] = now()
            return c

        kept = []

        # The lane's owner is settled by compare-and-swap on the lane record, then the request is linked;
        # an interrupted place leaves an unlinked lane, and rerunning place completes it.
        lane = update(st, "lanes/%s.json" % g.lane, f, create=True)
        update(st, "requests/%s.json" % g.request, lambda r: dict(r, lanes=sorted(set(r.get("lanes", []) + [g.lane]))))
        if kept:
            print(
                "fleet-ledger: lane %s stays %s: no new items. Its settings are stored and used from its next start%s."
                % (
                    g.lane,
                    kept[0],
                    "; `fleet-ledger set %s --state queued` or `fleet-ledger send %s TEXT` starts it again"
                    % (g.lane, g.lane)
                    if kept[0] == "cleared"
                    else " (a live session keeps the settings it started with)",
                )
            )
        # Items still marked notify (new now, or from a place whose message failed) are sent, then unmarked;
        # a failure between the two sends them again on the next place (at least once).
        added = [i for i in lane["items"] if i.get("notify")]
        if added:
            text = "New items in your ledger record (fleet-ledger lane %s): %s" % (
                g.lane,
                "; ".join(
                    "%s (done when: %s)" % (i["title"], i["done_when"]) if i["done_when"] else i["title"] for i in added
                ),
            )
            others = sorted({i["request"] for i in added if i.get("request")})
            for r in others:
                try:
                    rq = req if r == g.request else st.read("requests/%s.json" % r)[0]
                except NotFound:
                    rq = {}
                text += " | These come from another request, %s: %s. Its words: %s" % (
                    r,
                    rq.get("name", r),
                    rq.get("words", ""),
                )
            post(st, g.lane, w, text)
            sent = {i["title"] for i in added}

            def unmark(c):
                for i in c["items"]:
                    if i["title"] in sent:
                        i.pop("notify", None)
                return c

            update(st, "lanes/%s.json" % g.lane, unmark)
    elif g.c == "send":
        if (
            update(
                st,
                "lanes/%s.json" % g.lane,
                lambda c: dict(c, state="queued") if c.get("state") in ("idle", "cleared") else c,
            )
            is None
        ):
            sys.exit("fleet-ledger: no lane %s" % g.lane)
        post(st, g.lane, w, g.text)
    elif g.c == "set":
        if not g.state and g.host is None:
            sys.exit("fleet-ledger: set needs --state, --host or both")
        if g.host is not None and g.host and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", g.host):
            sys.exit("fleet-ledger: --host %r is not a machine id (letters, digits, dot, dash, underscore)" % g.host)

        def f(c):
            c = dict(c, last_active=now())
            if g.state:
                c["state"] = g.state
            if g.host is not None:
                c["host"] = g.host  # empty releases the lane to whichever watcher claims it first
                c["session"] = ""
            return c

        if update(st, "lanes/%s.json" % g.lane, f) is None:
            sys.exit("fleet-ledger: no lane %s" % g.lane)
    elif g.c == "lane":
        try:
            print(json.dumps(st.read("lanes/%s.json" % g.lane)[0], indent=1))
        except NotFound:
            sys.exit("fleet-ledger: no lane %s" % g.lane)
    elif g.c == "item":
        if update(st, "lanes/%s.json" % g.lane, set_item(g.lane, g.title, g.status, g.verdict)) is None:
            sys.exit("fleet-ledger: no lane %s" % g.lane)
    elif g.c == "ask":
        if g.item:
            try:
                lane = st.read("lanes/%s.json" % g.lane)[0]
            except NotFound:
                sys.exit("fleet-ledger: no lane %s" % g.lane)
            if g.item not in {i["title"] for i in lane.get("items", [])}:
                sys.exit("fleet-ledger: no item %r in lane %s" % (g.item, g.lane))
        st.write(
            "messages/%s-%s-lane.json" % (stamp(), g.lane),
            {
                "at": now(),
                "from_lane": g.lane,
                "item": g.item,
                "words": g.text,
                "kind": "blocked" if g.item else "question",
            },
            0,
        )
        if g.item:
            update(st, "lanes/%s.json" % g.lane, set_item(g.lane, g.item, "blocked", g.text))
    else:
        for p in ("requests", "lanes"):
            for name in st.list(p + "/"):
                if name.endswith(".json"):
                    d = st.read(name)[0]
                    print(
                        p[:-1],
                        d.get("slug"),
                        "|",
                        d.get("name"),
                        "|",
                        d.get("state", ""),
                        "|",
                        len(d.get("items", d.get("lanes", []))),
                    )


def main(argv=None):
    g = parser().parse_args(argv)
    run(g, open_store(config.load()))


if __name__ == "__main__":
    main()
