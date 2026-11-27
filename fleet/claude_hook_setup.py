"""Adds or removes the coordinator hook in Claude Code's user settings, leaving every other setting and hook as it is.

python -m fleet.claude_hook_setup --settings FILE --command CMD (--add | --remove)
Prints "changed" or "unchanged". A settings file that is not a JSON object is left alone (exit 2)."""

import argparse
import json
import os
import sys

EVENTS = ("SessionStart", "UserPromptSubmit")
TAG = "fleet-coord-hook"


def ours(h):
    return isinstance(h, dict) and TAG in str(h.get("command", ""))


def apply(cfg, command, add):
    hooks = cfg.setdefault("hooks", {})
    for ev in EVENTS:
        groups = hooks.get(ev, [])
        kept = []
        for grp in groups:
            if isinstance(grp, dict) and isinstance(grp.get("hooks"), list):
                rest = [h for h in grp["hooks"] if not ours(h)]
                if rest:
                    kept.append(dict(grp, hooks=rest))
            else:
                kept.append(grp)
        if add:
            kept.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
        if kept:
            hooks[ev] = kept
        else:
            hooks.pop(ev, None)
    if not hooks:
        cfg.pop("hooks")
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--settings", required=True)
    ap.add_argument("--command", required=True)
    m = ap.add_mutually_exclusive_group(required=True)
    m.add_argument("--add", action="store_true")
    m.add_argument("--remove", action="store_true")
    g = ap.parse_args(argv)
    try:
        with open(g.settings) as f:
            before = json.load(f)
    except FileNotFoundError:
        before = {}
    except ValueError:
        print("%s is not valid JSON; add the hook by hand" % g.settings, file=sys.stderr)
        sys.exit(2)
    if not isinstance(before, dict):
        print("%s is not a JSON object; add the hook by hand" % g.settings, file=sys.stderr)
        sys.exit(2)
    after = apply(json.loads(json.dumps(before)), g.command, g.add)
    if after == before or (not before and not after):
        print("unchanged")
        return
    os.makedirs(os.path.dirname(os.path.abspath(g.settings)), exist_ok=True)
    tmp = g.settings + ".tmp%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(after, f, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, os.stat(g.settings).st_mode & 0o777)
    except FileNotFoundError:
        pass
    os.replace(tmp, g.settings)
    print("changed")


if __name__ == "__main__":
    main()
