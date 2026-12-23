"""fleet-lane-mcp LANE: a stdio MCP server that lets one lane report on its own items and nothing else.

For a lane that runs without a shell (its command names no Bash tool), this is how it still reads its items, moves
them, and asks the coordinators. It offers three tools, each fixed to the lane given on the command line:

  lane_items          fleet-ledger lane LANE
  set_item            fleet-ledger item LANE TITLE --status STATUS [--verdict TEXT]
  ask_coordinator     fleet-ledger ask LANE TEXT [--item TITLE]

Each runs fleet-ledger with an argument list, never through a shell, so no text the agent passes is expanded or run,
and no other lane, message kind or ledger command is reachable. Text is capped at MAX_TEXT characters. Wire it in with
claude's --mcp-config, for example in a [lanes.overrides.<slug>] command:

  --mcp-config '{"mcpServers":{"fleet":{"command":"fleet-lane-mcp","args":["<slug>"]}}}'

The protocol is MCP over stdio: one JSON-RPC message per line (initialize, tools/list, tools/call, ping)."""

import json
import os
import shutil
import subprocess
import sys

from .config import role_error

MAX_TEXT = 4000
STATUSES = ["todo", "doing", "done", "blocked"]
PROTOCOL = "2025-06-18"


def tools():
    text = {"type": "string", "maxLength": MAX_TEXT}
    return [
        {
            "name": "lane_items",
            "description": "This lane's record: its items, their status and verdicts.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "set_item",
            "description": "Set one of this lane's items to todo, doing, done or blocked, with an optional verdict.",
            "inputSchema": {
                "type": "object",
                "properties": {"title": text, "status": {"type": "string", "enum": STATUSES}, "verdict": text},
                "required": ["title", "status"],
                "additionalProperties": False,
            },
        },
        {
            "name": "ask_coordinator",
            "description": "Send the coordinators a report or question from this lane; with item, that item is "
            "marked blocked on it.",
            "inputSchema": {
                "type": "object",
                "properties": {"text": text, "item": text},
                "required": ["text"],
                "additionalProperties": False,
            },
        },
    ]


def ledger_bin():
    here = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "fleet-ledger")
    return os.environ.get("FLEET_LEDGER_BIN") or (here if os.access(here, os.X_OK) else shutil.which("fleet-ledger"))


def plain(args, key, required=True):
    v = args.get(key, "")
    if not isinstance(v, str) or (required and not v.strip()):
        raise ValueError("%s must be %stext" % (key, "non-empty " if required else ""))
    if len(v) > MAX_TEXT:
        raise ValueError("%s is longer than %d characters" % (key, MAX_TEXT))
    if "\x00" in v or any(0xD800 <= ord(c) <= 0xDFFF for c in v):
        raise ValueError("%s holds a NUL or an unpaired surrogate character" % key)
    return v


def argv_for(lane, name, args):
    """The fleet-ledger arguments for one tool call; ValueError for anything else."""
    allowed = {"lane_items": set(), "set_item": {"title", "status", "verdict"}, "ask_coordinator": {"text", "item"}}
    if name not in allowed:
        raise ValueError("unknown tool %r" % name)
    extra = set(args) - allowed[name]
    if extra:
        raise ValueError("unknown argument(s): %s" % ", ".join(sorted(extra)))
    if name == "lane_items":
        return ["lane", lane]
    if name == "set_item":
        status = args.get("status")
        if status not in STATUSES:
            raise ValueError("status must be one of %s" % ", ".join(STATUSES))
        # options joined to their values with "=" and free text after "--", so text such as "-h" or "--item=x" is
        # only ever text, never an option of fleet-ledger
        verdict = plain(args, "verdict", required=False)
        return ["item", lane, "--status=" + status, "--verdict=" + verdict, "--", plain(args, "title")]
    item = plain(args, "item", required=False)
    return ["ask", lane, "--item=" + item, "--", plain(args, "text")]


def call(lane, name, args):
    try:
        argv = argv_for(lane, name, args if isinstance(args, dict) else {})
    except ValueError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    exe = ledger_bin()
    if not exe:
        return {"content": [{"type": "text", "text": "fleet-ledger is not installed"}], "isError": True}
    try:
        r = subprocess.run([exe, *argv], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"content": [{"type": "text", "text": "fleet-ledger timed out"}], "isError": True}
    out = (r.stdout + r.stderr).strip() or ("ok" if r.returncode == 0 else "failed")
    if r.returncode != 0:  # an error is shown short; a lane's own record (lane_items) is never cut
        out = out[-MAX_TEXT:]
    return {"content": [{"type": "text", "text": out}], "isError": r.returncode != 0}


def handle(lane, msg):
    """The reply to one JSON-RPC message, or None for a notification."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "initialize":
        version = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else PROTOCOL
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fleet-lane", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": tools()}
    elif method == "tools/call":
        name = params.get("name") if isinstance(params.get("name"), str) else ""
        result = call(lane, name, params.get("arguments") or {})
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or role_error(argv[0]):
        sys.exit("usage: fleet-lane-mcp LANE (a lane slug)")
    lane = argv[0]
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            try:
                reply = handle(lane, msg) if isinstance(msg, dict) else None
            except Exception as e:  # never end the server: the lane would lose its reports for the session
                mid = msg.get("id") if isinstance(msg, dict) else None
                reply = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": type(e).__name__}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
