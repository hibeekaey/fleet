"""fleet-coord-hook: a Claude Code hook that keeps a coordinator session's lane watch running.

Claude Code runs it on SessionStart and UserPromptSubmit with the hook event as JSON on stdin. When the session is a
coordinator, it adds an instruction to the session: keep `fleet-coord-watch` running under the Monitor tool and start
it again whenever it expires. Any other session gets nothing.

A session is a coordinator when FLEET_COORDINATOR_SESSION=1 is set in its environment, or when its session id is
marked: `fleet-coord-hook --mark` (a hook, for example a work-mode question, pipes the same event JSON into it) or
`fleet-coord-hook --mark --session ID`; `--unmark` removes the mark. Marks live in the state folder under coordinators/.
Exit 0 always: a broken hook must never block a prompt."""

import argparse
import json
import os
import re
import sys

from . import config

INSTRUCTION = (
    "This session is a fleet coordinator. Keep `{cmd}` running under your Monitor tool for as long as any lane you "
    "placed has open items: every line it prints is a lane event (PROMPT, MSG, BLOCKED, WAITING, DONE, CLEARED, NOPROGRESS, READFAIL) to route "
    "at once. If it is not running, or the monitor expired or stopped, start it again now with the same command."
)


def marks():
    d = os.path.join(config.state_dir(), "coordinators")
    os.makedirs(d, exist_ok=True)
    return d


def sid_ok(sid):
    return bool(sid) and re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", sid) is not None


def is_coordinator(sid):
    if os.environ.get("FLEET_COORDINATOR_SESSION") == "1":
        return True
    return sid_ok(sid) and os.path.exists(os.path.join(marks(), sid))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="fleet-coord-hook", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--mark", action="store_true")
    ap.add_argument("--unmark", action="store_true")
    ap.add_argument("--session", default="")
    ap.add_argument(
        "--watch", default="fleet-coord-watch", help="the watch command the session is told to keep running"
    )
    g = ap.parse_args(argv)
    try:
        event = {} if g.session or sys.stdin.isatty() else json.loads(sys.stdin.read() or "{}")
    except ValueError:
        event = {}
    sid = g.session or str(event.get("session_id", ""))
    if g.mark or g.unmark:
        if not sid_ok(sid):
            sys.exit("fleet-coord-hook: no usable session id (pass --session or the hook event on stdin)")
        p = os.path.join(marks(), sid)
        if g.mark:
            with open(p, "w") as f:
                f.write("coordinator\n")
        elif os.path.exists(p):
            os.remove(p)
        return
    try:
        if not is_coordinator(sid):
            return
        name = event.get("hook_event_name") or "UserPromptSubmit"
        print(
            json.dumps(
                {"hookSpecificOutput": {"hookEventName": name, "additionalContext": INSTRUCTION.format(cmd=g.watch)}}
            )
        )
    except Exception as e:
        print("fleet-coord-hook: %r" % e, file=sys.stderr)


if __name__ == "__main__":
    main()
