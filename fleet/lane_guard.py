"""fleet-lane-guard: a Claude Code PreToolUse hook that keeps a lane from opening a dialog nobody will answer and from
printing environment or secret values into its session.

Claude Code runs it before AskUserQuestion, EnterPlanMode, Bash and Monitor with the hook event as JSON on stdin, for
the lane's own calls and its subagents' alike. A lane (a session whose folder is under lanes.home) runs unattended in
tmux, so a dialog would stall it until someone attaches: the hook refuses the tool (exit 2) and tells the session to ask
the coordinator with `fleet-ledger ask` instead. A shell command that would print env or secret values (a Cloud Run or
App Hosting resource dump, doppler secrets, printenv; see env_guard) is refused unless its output goes straight into
`fleet-env-names`, which prints names only, or into a file or variable. Any other session, and any input or config it
cannot read, passes (exit 0).

When a hook runs past its own time limit Claude Code lets the call through unchecked, so a lane's shell command that
cannot be checked within TIME_LIMIT seconds, below that limit, is refused.

--home DIR overrides lanes.home from the fleet config."""

import argparse
import json
import os
import signal
import sys
import time

STARTED = time.monotonic()
TOOLS = ("AskUserQuestion", "EnterPlanMode")  # ExitPlanMode passes: a lane already in plan mode must get out
SHELL_TOOLS = ("Bash", "Monitor")  # their command's output lands in the session

REFUSAL = (
    "Blocked: {tool} opens a dialog, and lane {slug} runs unattended in tmux, so nobody would answer it. "
    'Ask the coordinator instead: `fleet-ledger ask {slug} "<question, options and your recommendation>" '
    '--item "<item title>"` (drop --item if it blocks nothing). Then carry on with any other eligible work; '
    "the answer is typed into this session. Never use plan mode in a lane: plan in text, then act."
)

PRINT_REFUSAL = (
    "Blocked: this command would print environment or secret values into lane {slug}'s session, which is kept as a "
    "transcript:\n{why}\nA filter does not make a dump safe (one dropped config.env and printed "
    "config.effectiveEnv; another matched a secret's name). Instead: pipe the dump straight into `fleet-env-names` "
    "for the names only; ask gcloud for the fields you need with --format='value(status.url,...)' naming no env, "
    "spec or template field; check a value by `| sha256sum`, `| wc -c` or `| grep -q`; or keep it out of the "
    'output (`X="$(doppler secrets get NAME --plain)"` used by a script, `> file` in the lane folder, `>/dev/null` '
    "for doppler secrets set)."
)


TIME_LIMIT = 7  # seconds; claude_hook_setup gives the hook 10

SLOW_REFUSAL = (
    "Blocked: this command could not be checked within {limit} seconds, so it may print environment or secret values "
    "into lane {slug}'s session. Nothing ran. Try it once more in case the machine was busy; if it is refused again, "
    "make it shorter or put the steps in a script file and run that."
)


def refuse_when_slow(slug):
    """Ends this process with a refusal TIME_LIMIT seconds after it started, whatever signal settings it was started
    with and even when the message cannot be written."""
    text = (SLOW_REFUSAL.format(limit=TIME_LIMIT, slug=slug) + "\n").encode(errors="backslashreplace")

    def stop(*_):
        try:
            os.set_blocking(2, False)
            os.write(2, text)
        finally:
            os._exit(2)

    signal.signal(signal.SIGALRM, stop)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])
    signal.setitimer(signal.ITIMER_REAL, max(1, TIME_LIMIT - (time.monotonic() - STARTED)))


def lane_of(cwd, home):
    """The lane slug when cwd is inside a lane folder under home, else ''."""
    if not cwd or not home:
        return ""
    home = os.path.realpath(os.path.expanduser(home))
    rel = os.path.relpath(os.path.realpath(cwd), home)
    if rel == "." or rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return ""
    return rel.split(os.sep)[0]


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="fleet-lane-guard", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--home", default="", help="the lanes home (default: lanes.home from the fleet config)")
    g = ap.parse_args(argv)
    try:
        event = json.loads(sys.stdin.read() or "{}")
        if not isinstance(event, dict):
            return 0
        home = g.home
        if not home:
            from . import config

            home = config.load()["lanes"]["home"]
        slug = lane_of(str(event.get("cwd") or ""), home)
        tool = str(event.get("tool_name") or "")
        why = []
        if slug and tool in SHELL_TOOLS:
            command = (event.get("tool_input") or {}).get("command")
            if isinstance(command, str):
                refuse_when_slow(slug)
                from .env_guard import refusals

                why = refusals(command)
                signal.setitimer(signal.ITIMER_REAL, 0)
    except (Exception, SystemExit) as e:  # a broken guard must never block a session
        print("fleet-lane-guard: %r" % (e,), file=sys.stderr)
        return 0
    if not slug:
        return 0
    if tool in TOOLS:
        print(REFUSAL.format(tool=tool, slug=slug), file=sys.stderr)
        return 2
    if why:
        print(PRINT_REFUSAL.format(slug=slug, why="\n".join("- " + w for w in why)), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
