"""fleet-lane-watch: reads the ledger and keeps one long-running agent session per lane with work.

Queued lane -> tmux session lane-<slug> running lanes.command in lanes.home/<slug>, with lanes.path at the front of its
PATH -> state running.
New inbox object -> typed into the lane's session and recorded once tmux accepted the text (at least once:
a kill between typing and recording types that one message again); the Enter follows half a second later
(so the agent does not read the pair as a paste). The lane is marked as owing the Enter of that message before its
text is typed, and cleared after the Enter. After a failed Enter or a kill, the owed Enter is sent on its own
(after the same half second) only if the message is recorded as typed into the same tmux session that is
there now; if that session was replaced, the message is typed again into the new one; if it was never
recorded as typed, the mark is dropped and the message delivered normally. A lone Enter is never sent for
text that is not in the current session.
The lane's agent settings: lanes.command with its --model and --effort set (the option's value replaced, or the
option added at the end) to the lane's own model and effort (fleet-ledger place --model/--effort), else its role's
values in this machine's [lanes.models] (place --role), each looked up on its own; a lane with neither gets
lanes.command exactly as written. The values used are written on the lane as "launched", for the lane map.
A lane idle lanes.idle_days -> session killed, state cleared; a delivered message counts as activity.
A cleared lane (fleet-ledger set --state cleared, by hand or a coordinator) whose session still runs here -> the
session is killed within a poll, after any Enter it owes, as the idle path does; the lane stays cleared.
A cleared lane starts fresh: its .started marker is dropped when its session ends (cleared by hand or by the idle path)
and on any pass that finds it cleared with no session, so a later place or set --state queued does not resume the old
conversation (which may belong to another sign-in, or hold work that was finished); the lane's notes carry what is kept.
A lane with no session that is cleared and queued again before any pass sees it cleared keeps its marker and resumes.
A marker that cannot be removed or written is told once per lane and does not fail the pass.
A running lane with a todo or doing item and nothing new for lanes.stall_minutes (no pane activity, delivery, move to
running or watcher start in that time) gets lanes.stall_message typed in (once per period) and a stalled message in the
ledger for the coordinators. A lane whose open items are all blocked is waiting on someone else and gets neither.

A lane runs on one machine only: a watcher writes its host (lanes.host, default the hostname) into the lane under a
generation-match condition before it starts the lane, and never starts, feeds or clears a lane another host holds;
there is no automatic takeover (fleet-ledger set LANE --host ID moves a lane by hand). One watcher per machine.
Restart-safe: one watcher per lane home (a lock in lanes.home), lane sessions are found by name
so a restarted watcher adopts them instead of starting them again, and the delivery record and
start attempts are written atomically after every change. --once runs one pass and exits 1 if it failed; 30 failed passes in a row stop the
watcher with exit 1 so the service manager restarts it and the failure shows.
A start fails when tmux refuses it, the lane command exits within a second, or its session is gone before the next pass
sees it alive; it is retried every FLEET_LANE_RETRY_S seconds. A lane that ran before resumes its conversation (claude
--continue, marked by lanes.home/<slug>/.started); when a resumed start fails and Claude Code keeps no conversation for
the lane's folder, the marker is dropped so the next try starts fresh. After START_FAILS_TOLD (3) failed starts in a
row (each within START_FAILS_GAP_S of the last), a start message in the ledger from the lane tells the coordinators,
once until the lane is seen running (recorded in lanes.home/.start-fails.json, so a restarted watcher does not repeat it).
Messages wait FLEET_LANE_SETTLE_S seconds (default 20) after a session starts, so the agent is ready to read them.
A lane pane that has sat quiet for PROMPT_QUIET_S seconds with an interactive prompt at its bottom (a Claude Code
dialog, trust, permission or y/n question) gets a prompt message in the ledger for the coordinators, once per distinct
prompt (recorded in lanes.home/.prompts.json, so a restarted watcher does not repeat it); no stall check is typed into
a pane that shows a prompt, since its Enter would pick the dialog's default answer. Text left unsent in Claude Code's
input box of an idle session counts as such a prompt. Every Enter the watcher sends is checked: if the text it
followed still sits in the input box a moment later (FLEET_ENTER_CHECK_S, default 1 s), the Enter is sent again.

Memory: each lane runs in its own systemd user scope, lane-<slug>.scope under fleet.slice, so every process it starts
(subagents, verifier, test runs, builds) shares one cgroup: above lanes.memory_high the lane is throttled, above
lanes.memory_max its largest process is killed (OOMPolicy=continue keeps the rest of the lane). fleet.slice, written by
install.sh, caps every lane together (lanes.memory_*_total) and asks systemd-oomd to kill the lane under the most memory
pressure, so the host stays answerable. A watcher whose systemd-run cannot make such a scope says so on start and runs
lanes without one. A lane's scope is stopped with its session, so processes it left behind go with it.
The host's memory pressure (PSI some avg60 in /proc/pressure/memory) held at lanes.pressure_avg60 or more for a minute
gets one memory message in the ledger per episode (until it falls below half), naming the lanes and processes that hold
the most memory. Running docker containers older than lanes.container_hours that no live lane owns (label
fleet.lane=<slug> or a compose folder under lanes.home/<slug>) get one containers message each; nothing is stopped.
Both host messages come from the lane host's id (lanes.host) as the lane."""

import calendar
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime

from . import config
from .ledger import awaits_progress
from .ledger import stamp as msg_stamp
from .store import NotFound, now, open_store, update

START_RETRY_S = float(os.environ.get("FLEET_LANE_RETRY_S", "60"))
MAX_FAILS = 30
START_CHECK_S = 1.0
START_FAILS_TOLD = 3  # failed starts in a row before the coordinators are told, once until the lane starts
START_FAILS_GAP_S = max(5 * START_RETRY_S, 300.0)  # failures further apart than this are not in a row
SWEEP_S, SWEEP_MAX = 3600.0, 500  # old messages are looked for this often, and this many are deleted in one pass
MESSAGE = re.compile(r"(?:messages|lanes/[^/]+/inbox)/(\d{8}T\d{6}Z)-[^/]+\.json")
INBOX_CHECK_S = float(os.environ.get("FLEET_INBOX_CHECK_S", "300"))
SETTLE_S = float(os.environ.get("FLEET_LANE_SETTLE_S", "20"))
PROMPT_QUIET_S = float(os.environ.get("FLEET_PROMPT_QUIET_S", "20"))
ENTER_TRIES = 3  # an Enter that left the text in the input box is sent again, up to this many times in all
PROMPT_LINES = 10  # the prompt text reported: the bottom of the pane
PROMPT_AT = (
    3  # a prompt waits in the last lines (a dialog's footer, a shell's read); the same words higher up are output
)
PROMPT = re.compile(
    r"esc to cancel|enter to (confirm|select)|do you want to proceed|would you like to proceed|trust (this|the) "
    r"(folder|files)|press enter to continue|\((y/n|yes/no)\)|\[(y/n)\]|type something",
    re.I,
)
RULE = re.compile(r"[\s\u2500-\u257f-]*\Z")
INPUT = re.compile(r"^\s*\u276f")
SLICE = "fleet.slice"  # install.sh writes it from systemd/fleet.slice.in: every lane's scope sits in it
PSI = "/proc/pressure/memory"
CGROUP_ROOT = "/sys/fs/cgroup"
PRESSURE_HOLD_S = float(os.environ.get("FLEET_PRESSURE_HOLD_S", "60"))
CONTAINER_CHECK_S = 600.0
BUSY = re.compile(
    r"esc to interrupt", re.I
)  # Claude Code's footer while it works; a working session waits on nothing  # Claude Code's input line, the agent's own prompt between two rules


def idle_box(lines):
    """True when the bottom of the pane is Claude Code's input box: a rule, then the input line."""
    return any(RULE.match(a) and INPUT.match(b) for a, b in zip(lines, lines[1:], strict=False))


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)")
DIM = re.compile(r"\x1b\[2m.*?(\x1b\[(0|22)m|$)")  # Claude Code draws the empty input box's hint dim


def plain(pane):
    return ANSI.sub("", pane)


def input_text(pane):
    """The text typed into Claude Code's input box but not sent, from a pane captured with escapes (-e); '' if none.
    The dim hint an empty box shows is not input."""
    lines = [x.rstrip() for x in pane.splitlines() if plain(x).strip()][-20:]
    rules = [i for i, x in enumerate(lines) if RULE.match(plain(x))]
    for top, bottom in reversed(list(zip(rules, rules[1:], strict=False))):
        # the box: a rule, the input line, its wrapped rows, a closing rule; a dialog's options have no rule below
        if bottom - top >= 2 and INPUT.match(plain(lines[top + 1])):
            rows = [plain(DIM.sub("", x)).replace("\u00a0", " ").strip() for x in lines[top + 1 : bottom]]
            return " ".join(rows).lstrip("\u276f").strip()
    return ""


def busy(pane):
    return any(BUSY.search(x) for x in plain(pane).splitlines()[-PROMPT_LINES:])


def prompt_text(pane):
    """The prompt at the bottom of a pane's text, or '' when none waits there."""
    lines = [x.rstrip() for x in plain(pane).splitlines() if x.strip()][-PROMPT_LINES:]
    if any(BUSY.search(x) for x in lines) or idle_box(lines[-5:]):
        return ""
    if not any(PROMPT.search(x) for x in lines[-PROMPT_AT:]):
        return ""
    return " ".join(" ".join(x.split()) for x in lines if not RULE.match(x))[:600]


OPERATORS = set(";&|<>()\n")  # an unquoted newline ends a command as ; does


def words(cmd):
    """The option words of a shell command's first simple command, as (start, end) pairs, and where they end: at the
    first unquoted ; & | < > ( ), newline or redirection (2>log included), at a `--` word (after it come positional
    arguments only), or at the end of cmd. Quotes and backslashes keep a word together."""
    i, n, out = 0, len(cmd), []
    while i < n:
        while i < n and cmd[i].isspace() and cmd[i] != "\n":
            i += 1
        if i >= n or cmd[i] in OPERATORS:
            break
        start, q = i, None
        while i < n:
            c = cmd[i]
            if q:
                if c == q:
                    q = None
                elif c == "\\" and q == '"':
                    i += 1
            elif c in "'\"":
                q = c
            elif c == "\\":
                i += 1
            elif c.isspace() or c in OPERATORS:
                break
            i += 1
        if word_value(cmd[start:i]) == "--":  # "--" and '--' too: the shell drops the quotes
            i = start
            break
        out.append((start, min(i, n)))
    i = min(i, n)
    if i < n and cmd[i] in "<>" and out and out[-1][1] == i and cmd[out[-1][0] : i].isdigit():
        i = out.pop()[0]  # 2>log: the digits are the redirection's file descriptor, not a word
    return out, i


def word_value(raw):
    try:
        v = shlex.split(raw)
    except ValueError:
        return None
    return v[0] if len(v) == 1 else None


def option_spans(cmd, opt):
    """Where opt sits in cmd's first simple command, as (start, end, value): `opt X` spans both words, `opt=X` one,
    and a bare opt with no value after it (the last word, or another option next) only itself. Fleet cannot know
    which options take a value, so a word shaped like opt is taken as opt even where it is another option's value."""
    (ws, _), out, k = words(cmd), [], 0
    while k < len(ws):
        a, b = ws[k]
        w = word_value(cmd[a:b]) or ""
        nxt = word_value(cmd[slice(*ws[k + 1])]) if k + 1 < len(ws) else None
        if w == opt and nxt is not None and not nxt.startswith("-"):
            out.append((a, ws[k + 1][1], nxt))
            k += 2
            continue
        if w == opt:
            out.append((a, b, ""))
        elif w.startswith(opt + "="):
            out.append((a, b, w[len(opt) + 1 :]))
        k += 1
    return out


def with_option(cmd, opt, value):
    """cmd with every `opt X`, `opt=X` or bare opt in its first simple command set to value, or ` opt value` added at
    the end of that command (before any ; & | or redirection) when it has none. Every other byte stays as written."""
    spans, new = option_spans(cmd, opt), "%s %s" % (opt, shlex.quote(value))
    if not spans:
        end = words(cmd)[1]
        head = cmd[:end].rstrip()
        return head + " " + new + cmd[len(head) :]
    for a, b, _ in reversed(spans):
        cmd = cmd[:a] + new + cmd[b:]
    return cmd


def lane_command(base, model="", effort=""):
    """The command a lane runs: base with --model and --effort set to the values given; base itself when none is."""
    if model:
        base = with_option(base, "--model", model)
    if effort:
        base = with_option(base, "--effort", effort)
    return base


def option_value(cmd, opt):
    """The value of the last opt in cmd's first simple command, or ''."""
    spans = option_spans(cmd, opt)
    return spans[-1][2] if spans else ""


def scope_args(unit, high="", mx=""):
    """systemd-run arguments that run a command in its own transient user scope under fleet.slice with these memory
    limits; the scope ends when its last process does."""
    a = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=" + SLICE, "-p", "OOMPolicy=continue"]
    a += ["--unit=" + unit] if unit else []
    a += ["-p", "MemoryHigh=" + high] if high else []
    a += ["-p", "MemoryMax=" + mx] if mx else []
    return a


def scoped(cmd, unit, high="", mx=""):
    """The shell command that runs cmd (a whole shell command line) in the scope unit: every process cmd starts lands in
    the scope's cgroup and under its memory limits."""
    return "exec %s -- /bin/sh -c %s" % (" ".join(shlex.quote(x) for x in scope_args(unit, high, mx)), shlex.quote(cmd))


def pressure(text):
    """(some avg10, some avg60) from /proc/pressure/memory, in percent."""
    for line in text.splitlines():
        if line.startswith("some "):
            f = dict(x.split("=", 1) for x in line.split()[1:] if "=" in x)
            return float(f.get("avg10", 0)), float(f.get("avg60", 0))
    return 0.0, 0.0


def size(n):
    return "%.1fG" % (n / 2**30) if n >= 2**30 else "%dM" % (n // 2**20)


def epoch(t):
    try:
        return calendar.timegm(time.strptime(t, "%Y%m%dT%H%M%SZ"))
    except (TypeError, ValueError):
        return 0


def atomic_json(path, obj):
    tmp = "%s.tmp%d" % (path, os.getpid())
    try:
        mode = os.stat(path).st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
    os.fchmod(fd, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Watcher:
    def __init__(self, cfg, store):
        self.cfg, self.st = cfg, store
        L = cfg["lanes"]
        self.home, self.cmd, self.prompt_t = L["home"], L["command"], L["prompt"]
        try:
            prog = shlex.split(self.cmd)[0]
        except (ValueError, IndexError):
            prog = ""
        self.is_claude = os.path.basename(prog) == "claude"
        self.idle_s, self.poll = float(L["idle_days"]) * 86400, float(L["poll_seconds"])
        self.sock = ["-L", L["tmux_socket"]] if L["tmux_socket"] else []
        self.stall_s, self.stall_msg, self.nudged = float(L["stall_minutes"]) * 60, L["stall_message"], {}
        self.host = L["host"] or socket.gethostname()
        self.path = config.lane_path(cfg)  # lanes.path first: tools a lane shell would not find on its own
        # the stall clock starts from the latest of: pane activity, a delivery, a move to running, this watcher's start
        self.started_at, self.woke = time.time(), {}
        self.marker_errors = set()  # (lane, remove|write) whose .started marker failed, told once until it works again
        self.prefix = cfg["store"]["prefix"]
        self.models = L["models"]
        self.overrides = L["overrides"]
        os.makedirs(self.home, exist_ok=True)
        self.seen_path = os.path.join(self.home, ".seen.json")
        self.tried_path = os.path.join(self.home, ".starts.json")
        self.seen = set(self._load(self.seen_path, []))
        self.mail = {}  # slug: the mail mark on the lane record this pass read
        self.listed = {}  # slug: ((mail mark, session), time) of the last listing whose messages were all delivered
        self.pending_path = os.path.join(self.home, ".pending-enter.json")
        pend = self._load(self.pending_path, {})
        self.pending = pend if isinstance(pend, dict) else {}
        self.errors, self.took = 0, True
        self.tried = self._load(self.tried_path, {})
        self.start_fails_path = os.path.join(self.home, ".start-fails.json")
        sf = self._load(self.start_fails_path, {})
        self.start_fails = sf if isinstance(sf, dict) else {}
        self.prompts_path = os.path.join(self.home, ".prompts.json")
        pr = self._load(self.prompts_path, {})
        self.prompts = pr if isinstance(pr, dict) else {}
        self.mem = (L["memory_high"], L["memory_max"])
        self.pressure_avg60, self.container_s = float(L["pressure_avg60"]), float(L["container_hours"]) * 3600
        self.health_path = os.path.join(self.home, ".health.json")
        h = self._load(self.health_path, {})
        self.health = h if isinstance(h, dict) else {}
        self.containers_at = self.swept_at = 0.0
        self.keep_s = float(L["keep_days"]) * 86400
        self.scopes = self.scope_check()

    @staticmethod
    def _load(p, empty):
        try:
            with open(p) as f:
                return json.load(f)
        except (OSError, ValueError):
            return empty

    def scope_check(self):
        """True when lanes can run in their own capped scope here: systemd-run makes a scope with these limits."""
        if not any(self.mem):
            return False
        why = ""
        if not shutil.which("systemd-run"):
            why = "systemd-run is not on PATH"
        else:
            try:
                r = subprocess.run([*scope_args("", *self.mem), "true"], capture_output=True, text=True, timeout=30)
                why = "" if r.returncode == 0 else (r.stderr.strip() or "exit %d" % r.returncode)
            except (OSError, subprocess.TimeoutExpired) as e:
                why = repr(e)
        if why:
            print(
                now(), "lanes run WITHOUT memory limits: no systemd user scope here:", why, file=sys.stderr, flush=True
            )
        return not why

    def stop_scope(self, n):
        """Ends whatever the lane's scope still runs once its session is gone (a server or test run it left behind)."""
        if self.scopes:
            subprocess.run(["systemctl", "--user", "stop", n + ".scope"], capture_output=True, timeout=60)

    def tm(self, *a, check=False):
        # tmux gives a new session's command this client's PATH, whatever -e PATH says
        env = dict(os.environ, PATH=self.path)
        return subprocess.run(["tmux", *self.sock, *a], capture_output=True, text=True, check=check, env=env)

    def alive(self, n):
        return self.tm("has-session", "-t", "=" + n).returncode == 0

    def tmux_time(self, n, fmt):
        v = self.tm("display-message", "-p", "-t", "=" + n + ":", fmt).stdout.strip()
        return int(v) if v.isdigit() else 0

    def prompt(self, lane, req):
        return (
            self.overrides.get(lane.get("slug"), {})
            .get("prompt", self.prompt_t)
            .format(
                lane_name=lane.get("name", lane["slug"]),
                lane_slug=lane["slug"],
                request_name=req.get("name", ""),
                request_words=req.get("words", ""),
            )
        )

    def settings(self, lane):
        """The model and effort for this lane: its own, else its role's in [lanes.models], each on its own; '' for
        none. A value that is not a plain word (the ledger is shared) or a role this machine has no row for is
        skipped with a note, never run."""
        slug, role = lane["slug"], lane.get("role") or ""
        row = {}
        if role:
            if config.role_error(role) or role not in self.models:
                print(
                    now(),
                    "lane",
                    slug,
                    "role",
                    repr(role),
                    "has no row in lanes.models here",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                row = self.models[role]
        out = []
        for k in config.MODEL_KEYS:
            v = lane.get(k) or ""
            if v and config.value_error(k, v):
                print(now(), "lane", slug, "ignoring", config.value_error(k, v), file=sys.stderr, flush=True)
                v = ""
            out.append(v or row.get(k, ""))
        return out

    def trust(self, wd):
        cj = os.path.join(os.path.expanduser("~"), ".claude.json")
        try:
            with open(cj) as f:
                cfg = json.load(f)
        except FileNotFoundError:
            cfg = {}
        except (OSError, ValueError) as e:
            print(now(), "not touching unreadable", cj, repr(e), file=sys.stderr, flush=True)
            return
        if (
            not isinstance(cfg, dict)
            or not isinstance(cfg.get("projects", {}), dict)
            or not isinstance(cfg.get("projects", {}).get(wd, {}), dict)
        ):
            print(now(), "not touching", cj, "(unexpected shape)", file=sys.stderr, flush=True)
            return
        if cfg.get("projects", {}).get(wd, {}).get("hasTrustDialogAccepted"):
            return
        cfg.setdefault("projects", {}).setdefault(wd, {})["hasTrustDialogAccepted"] = True
        atomic_json(cj, cfg)

    def start(self, lane):
        slug = lane["slug"]
        n, wd = "lane-" + slug, os.path.join(self.home, slug)
        os.makedirs(wd, exist_ok=True)
        try:
            req = self.st.read("requests/%s.json" % lane["request"])[0]
        except NotFound:
            req = {}
        own = self.overrides.get(slug, {}).get("command", self.cmd)
        try:
            is_claude = os.path.basename(shlex.split(own)[0]) == "claude"
        except (ValueError, IndexError):
            is_claude = False
        if is_claude:
            self.trust(wd)
        marker = os.path.join(wd, ".started")
        resume = os.path.exists(marker)
        model, effort = self.settings(lane)
        base = lane_command(own, model, effort)
        cmd = base + (" --continue" if resume and is_claude else "") + " " + shlex.quote(self.prompt(lane, req))
        env = ["-e", "PATH=" + self.path]
        if self.scopes:
            if not self.alive(n):
                self.stop_scope(n)  # a scope left from the lane's last session would refuse the name
            cmd = scoped(cmd, n, *self.mem)
            env += (
                ["-e", "XDG_RUNTIME_DIR=" + os.environ["XDG_RUNTIME_DIR"]] if os.environ.get("XDG_RUNTIME_DIR") else []
            )
        r = self.tm("new-session", "-d", "-s", n, *env, "-c", wd, cmd)
        if r.returncode != 0:
            if self.alive(n):
                self.mark_started(slug)
                print(now(), "adopted", n, flush=True)
            else:
                self.start_failed(slug, n, r.stderr.strip())
                return
        else:
            time.sleep(START_CHECK_S)
            if not self.alive(n):
                self.start_failed(
                    slug, n, "the lane command exited at once" + self.fresh_next(slug, resume and is_claude)
                )
                return
            self.mark_started(slug)
            print(now(), "started", n, flush=True)
        # Not a success yet: a session that dies before the next pass sees it alive is a failed start (_stage).
        self.start_fails[slug] = dict(
            self.fail_entry(slug), pending=True, resumed=bool(r.returncode == 0 and resume and is_claude)
        )
        atomic_json(self.start_fails_path, self.start_fails)
        self.woke[slug] = time.time()
        fields = dict(state="running", session=n, last_active=now())
        if r.returncode == 0:  # what this session runs, for the lane map; an adopted session's settings are unknown
            fields["launched"] = {
                k: "" if config.value_error(k, v) else v  # "${MODEL}" and the like: unknown until the shell runs it
                for k, v in ((k, option_value(base, "--" + k)) for k in config.MODEL_KEYS)
            }
        # a lane cleared while its session started stays cleared; the next pass ends the session
        update(
            self.st,
            "lanes/%s.json" % slug,
            lambda c: (
                dict(c, **dict(fields, state=c.get("state"))) if c.get("state") == "cleared" else dict(c, **fields)
            ),
        )

    def has_conversation(self, wd):
        """Whether Claude Code keeps a conversation for folder wd (~/.claude/projects/<wd, each non-alphanumeric
        character as ->/*.jsonl). Unknown layouts read as none, which only costs a resume."""
        d = os.path.join(os.path.expanduser("~"), ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", wd))
        try:
            return any(f.endswith(".jsonl") for f in os.listdir(d))
        except OSError:
            return False

    def fresh_next(self, slug, resumed):
        """After a resumed start died at once: with no conversation to continue (claude --continue then exits at once,
        every try; lane-dependabot, 22 Dec 2026, 652 failed starts), drop the marker so the next try starts fresh. A
        conversation that exists is kept, and the failure is only counted."""
        if not resumed:  # resumed only when the lane's own command is claude
            return ""
        wd = os.path.join(self.home, slug)
        if self.has_conversation(wd):
            return " while resuming (its conversation is kept)"
        if self.drop_marker(slug) is None:
            return " while resuming with no conversation to continue; its .started marker could not be removed"
        return " while resuming with no conversation to continue; the next start is fresh"

    def fail_entry(self, slug):
        """The lane's failed-start record; failures more than START_FAILS_GAP_S apart (a lane cleared and queued again,
        a watcher down for a while) are not in a row, so an old record starts again from zero."""
        f = self.start_fails.get(slug)
        try:
            f = {"count": int(f["count"]), "told": f["told"] is True, "at": float(f["at"])}
        except (TypeError, KeyError, ValueError):
            return {"count": 0, "told": False, "at": 0.0}
        return f if time.time() - f["at"] <= START_FAILS_GAP_S else {"count": 0, "told": False, "at": 0.0}

    def start_failed(self, slug, n, why):
        """Counts a failed start (the pass fails too). START_FAILS_TOLD in a row tell the coordinators once, until the
        lane starts; a failed report is retried at the next failed start."""
        print(now(), "start failed", n, why, file=sys.stderr, flush=True)
        self.errors += 1
        f = self.fail_entry(slug)
        f = self.start_fails[slug] = dict(f, count=f["count"] + 1, at=time.time())
        if f["count"] >= START_FAILS_TOLD and not f["told"]:
            try:
                self.st.write(
                    "messages/%s-%s-lane.json" % (msg_stamp(), slug),
                    {
                        "at": now(),
                        "from_lane": slug,
                        "item": "",
                        "kind": "start",
                        "words": "%s on %s failed to start %d times in a row (last: %s); the watcher retries every %gs."
                        % (n, self.host, f["count"], why[:300], START_RETRY_S),
                    },
                    0,
                )
                f["told"] = True
            except Exception as e:
                print(now(), "start report failed", n, repr(e), file=sys.stderr, flush=True)
        atomic_json(self.start_fails_path, self.start_fails)

    def start_ok(self, slug):
        """A lane seen alive on a pass after its start: failed starts count from zero again, and are reported again."""
        if slug in self.start_fails:
            del self.start_fails[slug]
            atomic_json(self.start_fails_path, self.start_fails)

    def marker_error(self, slug, what, e):
        """A marker that cannot be read or changed (a folder not writable, a .started that is a directory) is told once
        per lane and never fails the pass: one odd lane folder must not stop the watcher for every lane."""
        if (slug, what) not in self.marker_errors:
            self.marker_errors.add((slug, what))
            print(
                now(), "lane-" + slug, "could not", what, "its .started marker:", repr(e), file=sys.stderr, flush=True
            )

    def drop_marker(self, slug):
        """Removes the lane's .started marker: True when removed, False when there was none, None when it could not."""
        try:
            os.remove(os.path.join(self.home, slug, ".started"))
        except FileNotFoundError:
            return False
        except OSError as e:
            self.marker_error(slug, "remove", e)
            return None
        self.marker_errors.discard((slug, "remove"))
        return True

    def start_fresh(self, slug):
        """A cleared lane's next start is fresh: its .started marker goes (the conversation itself is kept on disk)."""
        if self.drop_marker(slug):
            print(now(), "lane-" + slug, "cleared: its next start is fresh", flush=True)

    def mark_started(self, slug):
        """A lane whose session ran (started or adopted) resumes its conversation on its next start."""
        marker = os.path.join(self.home, slug, ".started")
        try:
            if not os.path.exists(marker):
                os.makedirs(os.path.dirname(marker), exist_ok=True)
                with open(marker, "w") as f:
                    f.write(now())
        except OSError as e:
            self.marker_error(slug, "write", e)
            return
        self.marker_errors.discard((slug, "write"))

    def stall(self, slug, n, act):
        """A running lane with a todo or doing item and no session activity for stall_minutes gets one status check per period
        (a lane whose open items are all blocked is waiting on someone else and gets none; awaits_progress)."""
        t = time.time()
        quiet_since = max(act, self.woke.get(slug, 0), self.started_at)
        if (
            not self.stall_s
            or not act
            or t - quiet_since <= self.stall_s
            or t - self.nudged.get(slug, 0) <= self.stall_s
        ):
            return
        minutes = int(self.stall_s // 60)
        tgt = "=" + n + ":"
        if self.tm("send-keys", "-t", tgt, "-l", self.stall_msg.replace("{minutes}", str(minutes))).returncode != 0:
            print(now(), "stall check failed", n, "will retry next pass", file=sys.stderr, flush=True)
            return
        time.sleep(0.5)
        if self.enter(tgt).returncode != 0:
            print(now(), "stall check Enter failed", n, "will retry next pass", file=sys.stderr, flush=True)
            return
        self.nudged[slug] = t
        self.st.write(
            "messages/%s-%s-lane.json" % (msg_stamp(), slug),
            {
                "at": now(),
                "from_lane": slug,
                "item": "",
                "kind": "stalled",
                "words": "Quiet %d minutes with open items; status check sent to the lane." % minutes,
            },
            0,
        )
        print(now(), "stall", n, flush=True)

    def enter(self, tgt):
        """Sends Enter, then checks that the session took the text: the input box is empty or the session is working.
        An Enter that did not register (the text still sits in the box) is sent again. Returns tmux's result; self.took
        is False when every try left the text in the box."""
        wait = float(os.environ.get("FLEET_ENTER_CHECK_S", "1"))
        self.took = True
        for _ in range(ENTER_TRIES):
            r = self.tm("send-keys", "-t", tgt, "Enter")
            if r.returncode != 0:
                return r
            time.sleep(wait)
            c = self.tm("capture-pane", "-e", "-p", "-t", tgt)
            if c.returncode != 0 or busy(c.stdout) or prompt_text(c.stdout) or not input_text(c.stdout):
                return r
            print(now(), "Enter did not register in", tgt, "sending it again", file=sys.stderr, flush=True)
        self.took = False
        return r

    def prompted(self, slug, n, act):
        """True when the lane's pane waits on a prompt; a new one is written to the ledger once, as kind prompt."""
        if not act or time.time() - act < PROMPT_QUIET_S:
            return False  # a prompt sits still; a pane still printing is working, whatever its text says
        r = self.tm("capture-pane", "-e", "-p", "-t", "=" + n + ":")
        text = prompt_text(r.stdout) if r.returncode == 0 else ""
        if not text and r.returncode == 0 and not busy(r.stdout):
            unsent = input_text(r.stdout)
            if unsent:  # typed but never sent: the lane waits on an Enter nobody will press
                text = "Unsent text in the input box (an Enter did not register): " + unsent[:400]
        if not text:
            if slug in self.prompts:
                self.prompts.pop(slug)
                atomic_json(self.prompts_path, self.prompts)
            return False
        key = hashlib.sha1(re.sub(r"\d+", "#", text).encode()).hexdigest()[:12]
        if self.prompts.get(slug) != key:
            try:
                self.st.write(
                    "messages/%s-%s-lane.json" % (msg_stamp(), slug),
                    {"at": now(), "from_lane": slug, "item": "", "kind": "prompt", "words": text},
                    0,
                )
            except Exception as e:  # reported on a later pass; the other lanes go on
                print(now(), "prompt report failed", n, repr(e), file=sys.stderr, flush=True)
                self.errors += 1
                return True
            self.prompts[slug] = key
            atomic_json(self.prompts_path, self.prompts)
            print(now(), "prompt", n, text[:120], flush=True)
        return True

    def session_id(self, n):
        return self.tm("display-message", "-p", "-t", "=" + n + ":", "#{session_id}#{session_created}").stdout.strip()

    def settle_owed(self, slug, n, sid):
        """Settles the Enter the lane owes, if any: sent when its message is recorded as typed into session sid (the
        one there now), else the message is marked for typing again. True when an Enter was sent, False when none was
        owed or sendable, None when the Enter failed (counted; the debt stays for the next pass)."""
        if slug not in self.pending:
            return False
        owed = self.pending[slug] if isinstance(self.pending[slug], dict) else {}
        key, sent = owed.get("key"), False
        if key in self.seen and owed.get("session") == sid and sid:
            time.sleep(0.5)
            if self.enter("=" + n + ":").returncode != 0:
                self.errors += 1
                return None
            sent = True
        elif key in self.seen:
            self.seen.discard(key)
            atomic_json(self.seen_path, sorted(self.seen))
        self.pending.pop(slug)
        atomic_json(self.pending_path, self.pending)
        return sent

    def kill(self, n):
        """Ends the lane's session. False (counted) when it could not be ended."""
        if self.tm("kill-session", "-t", "=" + n).returncode != 0 and self.alive(n):
            print(now(), "clear failed", n, file=sys.stderr, flush=True)
            self.errors += 1
            return False
        self.stop_scope(n)
        return True

    def forget_prompt(self, slug):
        """After the ledger records the ended session: a restarted lane at the same prompt is new."""
        if self.prompts.pop(slug, None) is not None:
            atomic_json(self.prompts_path, self.prompts)

    def still_cleared(self, name):
        """The lane, read now, is cleared and held by this host or none."""
        try:
            lane = self.st.read(name)[0]
        except NotFound:
            return False
        return lane.get("state") == "cleared" and lane.get("host") in (None, "", self.host)

    def end(self, slug, n, name):
        """A cleared lane's live session is ended the way an idle one is: any Enter it owes is sent first (so a typed
        message is not left half delivered), then the session is killed; the lane stays cleared. The lane is read again
        just before the kill, so one placed or sent to since this pass read it keeps its session (one queued in the
        moment between that read and the kill is started again, fresh, on a later pass). A lane moved to another
        host meanwhile is left alone. An owed Enter that did not register leaves its message to be typed again at the
        lane's next start, rather than lost with the session."""
        if not self.still_cleared(name):
            return
        owed = self.pending.get(slug)
        key = owed.get("key") if isinstance(owed, dict) else None
        self.took = True
        sent = self.settle_owed(slug, n, self.session_id(n))
        if sent is None:
            return
        rescued = sent and not self.took and key in self.seen
        if rescued:
            self.seen.discard(key)
            atomic_json(self.seen_path, sorted(self.seen))
        if not self.still_cleared(name) or not self.kill(n):
            if rescued:  # the session stays, with the text in its box: typing it again would double it
                self.seen.add(key)
                atomic_json(self.seen_path, sorted(self.seen))
            return
        update(self.st, name, lambda c: dict(c, session="") if c.get("state") == "cleared" else c)
        self.forget_prompt(slug)
        self.start_fresh(slug)
        print(now(), "ended", n, "(lane cleared)", flush=True)

    def deliver(self, slug):
        """Type the lane's new messages. An inbox is listed when the record's mail mark changed, and every
        INBOX_CHECK_S in any case (a sender killed before it wrote the mark). A record with no mark is always listed."""
        n, got = "lane-" + slug, False
        if time.time() - self.tmux_time(n, "#{session_created}") < SETTLE_S:
            return False
        sid = self.session_id(n)
        owed = self.settle_owed(slug, n, sid)
        if owed is None:
            return False
        got = owed  # an owed Enter completed a delivery: it counts as activity like any other
        mail = self.mail.get(slug)
        was, at = self.listed.get(slug, (None, 0.0))
        due = not mail or was != (mail, sid) or time.time() - at >= INBOX_CHECK_S
        began, failed = time.time(), self.errors
        for name in self.st.list("lanes/%s/inbox/" % slug) if due else ():
            key = self.prefix + name
            if key in self.seen:
                continue
            try:
                text = self.st.read(name)[0].get("text", "")
            except NotFound:
                continue
            t = "=" + n + ":"
            self.pending[slug] = {"key": key, "session": sid}
            atomic_json(self.pending_path, self.pending)
            if self.tm("send-keys", "-t", t, "-l", "Message from the coordinator: " + text).returncode != 0:
                self.pending.pop(slug)
                atomic_json(self.pending_path, self.pending)
                print(now(), "delivery failed", n, "will retry", file=sys.stderr, flush=True)
                self.errors += 1
                break
            self.seen.add(key)
            atomic_json(self.seen_path, sorted(self.seen))
            got = True
            time.sleep(0.5)
            if self.enter(t).returncode != 0:
                print(now(), "Enter failed", n, "will retry the Enter only", file=sys.stderr, flush=True)
                self.errors += 1
                break
            self.pending.pop(slug)
            atomic_json(self.pending_path, self.pending)
        if due and self.errors == failed:  # a failed delivery lists again on the next pass
            self.listed[slug] = ((mail, sid), began)
        if got:
            update(
                self.st, "lanes/%s.json" % slug, lambda c: dict(c, last_active=max(now(), c.get("last_active") or ""))
            )
            print(now(), "delivered to", n, flush=True)
        return got

    def stage(self):
        """One pass. Raises when any lane failed to start or take a message, so the pass counts as failed."""
        self.errors = 0
        self.check_host()  # first: it must still report when the ledger reads below time out under memory pressure
        self._stage()
        if self.errors:
            raise RuntimeError("%d lane start or delivery failure(s) this pass" % self.errors)

    def check_host(self):
        """The host checks: memory pressure, then old containers. Never fails the pass; a failed report is retried."""
        for f in (self.check_pressure, self.check_containers, self.sweep):
            try:
                f()
            except Exception as e:
                print(now(), f.__name__, "failed:", repr(e), file=sys.stderr, flush=True)

    def host_message(self, kind, words):
        self.st.write(
            "messages/%s-%s-lane.json" % (msg_stamp(), re.sub(r"[^A-Za-z0-9._-]", "-", self.host)),
            {"at": now(), "from_lane": self.host, "item": "", "kind": kind, "words": words},
            0,
        )

    def lane_memory(self):
        """[(lanes, bytes)] for each cgroup a lane session runs in, largest first; lanes sharing a cgroup share a row."""
        r = self.tm("list-panes", "-a", "-F", "#{session_name} #{pane_pid}")
        groups = {}
        for line in r.stdout.splitlines() if r.returncode == 0 else []:
            name, _, pid = line.partition(" ")
            if not name.startswith("lane-"):
                continue
            try:
                with open("/proc/%s/cgroup" % pid) as f:
                    cg = f.read().strip().rsplit(":", 1)[-1]
            except OSError:
                continue
            groups.setdefault(cg, set()).add(name)
        out = []
        for cg, names in groups.items():
            try:
                with open(CGROUP_ROOT + cg + "/memory.current") as f:
                    out.append(("+".join(sorted(names)), int(f.read())))
            except (OSError, ValueError):
                pass
        return sorted(out, key=lambda x: -x[1])

    @staticmethod
    def top_processes(k=3):
        """[(command, cgroup leaf, bytes)] of the k processes with the most resident memory."""
        page, out = os.sysconf("SC_PAGE_SIZE"), []
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open("/proc/%s/statm" % pid) as f:
                    rss = int(f.read().split()[1]) * page
                with open("/proc/%s/comm" % pid) as f:
                    comm = f.read().strip()
                with open("/proc/%s/cgroup" % pid) as f:
                    leaf = f.read().strip().rsplit("/", 1)[-1]
            except (OSError, ValueError, IndexError):
                continue
            out.append((comm, leaf, rss))
        return sorted(out, key=lambda x: -x[2])[:k]

    def check_pressure(self):
        """Memory pressure held at pressure_avg60 or more for PRESSURE_HOLD_S: one message per episode."""
        if not self.pressure_avg60:
            return
        try:
            with open(PSI) as f:
                avg10, avg60 = pressure(f.read())
        except OSError:
            return  # no PSI on this kernel
        t, h = time.time(), self.health
        if avg60 < self.pressure_avg60 / 2:
            if h.get("high_since") or h.get("reported"):
                h.pop("high_since", None), h.pop("reported", None)
                atomic_json(self.health_path, h)
            return
        if avg60 < self.pressure_avg60 or h.get("reported"):
            return
        if not h.get("high_since"):
            h["high_since"] = t
            atomic_json(self.health_path, h)
        if t - h["high_since"] < PRESSURE_HOLD_S:
            return
        lanes = ", ".join("%s %s" % (n, size(b)) for n, b in self.lane_memory()[:5]) or "none found"
        procs = ", ".join("%s (%s) %s" % (c, leaf, size(b)) for c, leaf, b in self.top_processes())
        words = (
            "Memory pressure on %s: some avg60 %.1f%% (avg10 %.1f%%) for %d s. Lanes by memory: %s. "
            "Largest processes: %s. Stop or shrink the heaviest work before the host stalls."
            % (self.host, avg60, avg10, t - h["high_since"], lanes, procs)
        )
        print(now(), "memory pressure:", words, file=sys.stderr, flush=True)
        self.host_message("memory", words)
        h["reported"] = True
        atomic_json(self.health_path, h)

    def containers(self):
        """[(id, name, created epoch, lane label, compose folder)] of the running docker containers; [] without docker."""
        if not self.container_s or not shutil.which("docker"):
            return []
        fmt = '{{.ID}}\t{{.Names}}\t{{.CreatedAt}}\t{{.Label "fleet.lane"}}\t'
        fmt += '{{.Label "com.docker.compose.project.working_dir"}}'
        r = subprocess.run(["docker", "ps", "--no-trunc", "--format", fmt], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError("docker ps: " + r.stderr.strip()[:200])
        out = []
        for line in r.stdout.splitlines():
            f = (line.split("\t") + [""] * 5)[:5]
            try:  # 2026-12-21 05:03:07 +0000 UTC
                created = datetime.strptime(" ".join(f[2].split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
            except ValueError:
                continue
            out.append((f[0], f[1], created, f[3], f[4]))
        return out

    def sweep(self):
        """Delete messages older than keep_days. One its lane has not been given stays, and so does every other object."""
        if not self.keep_s or time.time() - self.swept_at < SWEEP_S:
            return
        self.swept_at = time.time()
        edge, old = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(time.time() - self.keep_s)), []
        for name in self.st.list("messages/") + self.st.list("lanes/", children=False):
            m = MESSAGE.fullmatch(name)
            if m and m.group(1) < edge and (name.startswith("messages/") or self.prefix + name in self.seen):
                old.append(name)
        if not old:
            return
        if len(old) > SWEEP_MAX:
            self.swept_at = 0.0  # the rest on the next passes
        old = old[:SWEEP_MAX]
        self.st.delete(old)
        self.seen -= {self.prefix + n for n in old}
        atomic_json(self.seen_path, sorted(self.seen))
        print(now(), "deleted", len(old), "messages older than", edge, flush=True)

    def check_containers(self):
        """Running containers older than container_hours that no live lane owns: one message per new container."""
        if not self.container_s or time.time() - self.containers_at < CONTAINER_CHECK_S:
            return
        self.containers_at = time.time()
        found = self.containers()
        r = self.tm("list-sessions", "-F", "#{session_name}")
        live = {x[5:] for x in r.stdout.split() if x.startswith("lane-")} if r.returncode == 0 else set()

        def owned(label, folder):
            if label in live:
                return True
            rel = os.path.relpath(folder, self.home) if folder else ".."
            return not rel.startswith("..") and rel.split(os.sep)[0] in live

        seen = set(self.health.get("containers", []))
        stray = [c for c in found if time.time() - c[2] > self.container_s and not owned(c[3], c[4])]
        new = [c for c in stray if c[0] not in seen]
        if new:
            words = (
                "Docker containers on %s running over %g h that no live lane owns: %s. They hold memory outside every "
                "lane's limit; remove each with docker rm -f NAME once nothing needs it. A lane labels its own with "
                "--label fleet.lane=<slug>."
                % (
                    self.host,
                    self.container_s / 3600,
                    ", ".join("%s (%d h)" % (c[1], (time.time() - c[2]) // 3600) for c in new),
                )
            )
            self.host_message("containers", words)
            print(now(), "containers:", words, file=sys.stderr, flush=True)
        keep = sorted({c[0] for c in stray})  # a container that stops or is claimed is forgotten
        if keep != sorted(seen):
            self.health["containers"] = keep
            atomic_json(self.health_path, self.health)

    def claim(self, name):
        """Writes this machine as the lane's host under a generation-match condition. True when the lane is ours."""

        def f(c):
            if c.get("host") == self.host:
                return None
            if c.get("host"):
                raise LookupError(c["host"])
            return dict(c, host=self.host)

        try:
            update(self.st, name, f)
        except LookupError as e:
            print(now(), "lane", name, "belongs to", e.args[0], file=sys.stderr, flush=True)
            return False
        try:
            return self.st.read(name)[0].get("host") == self.host
        except NotFound:
            return False

    def _stage(self):
        for name in self.st.list("lanes/"):
            if not name.endswith(".json"):
                continue
            try:
                lane = self.st.read(name)[0]
            except NotFound:
                continue
            slug = lane["slug"]
            if lane.get("host") and lane["host"] != self.host:
                continue  # another machine runs this lane; it moves only by hand (fleet-ledger set --host)
            n, s = "lane-" + slug, lane.get("state", "queued")
            live = self.alive(n)
            pend = self.start_fails.get(slug)
            if not live and isinstance(pend, dict) and pend.get("pending"):
                if s in ("queued", "running"):
                    # started, but gone before this pass saw it alive: a failed start (claude can take longer than
                    # START_CHECK_S to give up on a resume)
                    self.start_fails[slug] = dict(pend, pending=False)
                    self.start_failed(
                        slug,
                        n,
                        "the lane session ended before the next pass" + self.fresh_next(slug, pend.get("resumed")),
                    )
                else:  # cleared or idle on purpose: nothing failed
                    self.start_ok(slug)
            elif live:
                self.start_ok(slug)
            if s == "cleared" and not live:
                self.start_fresh(slug)
            if s in ("queued", "running") and not live:
                if time.time() - self.tried.get(slug, 0) > START_RETRY_S:
                    self.tried[slug] = time.time()
                    atomic_json(self.tried_path, self.tried)
                    if self.claim(name):
                        self.start(lane)
            elif live and s in ("queued", "running", "idle"):
                if not lane.get("host") and not self.claim(name):
                    print(
                        now(),
                        n,
                        "runs here but the ledger gives the lane to another machine",
                        file=sys.stderr,
                        flush=True,
                    )
                    self.errors += 1
                    continue
                self.mark_started(slug)
                self.mail[slug] = lane.get("mail")
                got = self.deliver(slug)
                act = self.tmux_time(n, "#{session_activity}")
                if got:  # the delivery wrote last_active; the clock comes from that fresh record, not the snapshot
                    try:
                        lane = self.st.read(name)[0]
                    except NotFound:
                        continue
                last = max(epoch(lane.get("last_active")), act)
                items = lane.get("items", [])
                openw = any(i["status"] != "done" for i in items)
                quiet = time.time() - act > 60
                new = (
                    "running"
                    if (s == "queued" or (s == "idle" and (openw or got)))
                    else "idle"
                    if (s == "running" and items and not openw and quiet)
                    else s
                )
                if new != s or last > epoch(lane.get("last_active")) + 300:
                    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(last))
                    update(
                        self.st,
                        name,
                        lambda c, new=new, n=n, stamp=stamp: dict(
                            c,
                            # a lane cleared since this pass read it stays cleared, and its session ends next pass
                            state="cleared" if c.get("state") == "cleared" else new,
                            session=n,
                            last_active=max(stamp, c.get("last_active") or ""),
                        ),
                    )
                    print(now(), n, s, "->", new, flush=True)
                if got or (new == "running" and s != "running"):
                    self.woke[slug] = time.time()
                waiting = self.prompted(slug, n, act)
                if s == "running" and awaits_progress(items) and not waiting:
                    self.stall(slug, n, act)
                if time.time() - last > self.idle_s:
                    if not self.kill(n):
                        continue
                    update(self.st, name, lambda c: dict(c, state="cleared", session=""))
                    self.forget_prompt(slug)
                    print(now(), "cleared", n, flush=True)
                    self.start_fresh(slug)
            elif live and s == "cleared":
                self.end(slug, n, name)
            elif s == "cleared" and lane.get("session"):  # ended, but the write that recorded it failed
                update(self.st, name, lambda c: dict(c, session="") if c.get("state") == "cleared" else c)
                self.forget_prompt(slug)
            elif s == "idle" and time.time() - epoch(lane.get("last_active")) > self.idle_s:
                update(self.st, name, lambda c: dict(c, state="cleared", session="") if c.get("state") == "idle" else c)


def single_instance(home):
    os.makedirs(home, exist_ok=True)
    p = os.path.join(home, ".watch.lock")
    fd = open(p, "a+")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("fleet-lane-watch: another watcher holds %s" % p)
    fd.seek(0)
    fd.truncate()
    fd.write(str(os.getpid()))
    fd.flush()
    return fd


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cfg = config.load()
    lock = single_instance(cfg["lanes"]["home"])
    w = Watcher(cfg, open_store(cfg))
    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    fails = 0
    while not stop:
        try:
            w.stage()
            fails = 0
        except Exception as e:
            fails += 1
            print(now(), "pass failed:", repr(e), file=sys.stderr, flush=True)
            if "--once" in argv or fails >= MAX_FAILS:
                sys.exit("fleet-lane-watch: %d failed pass(es) in a row, stopping" % fails)
        if "--once" in argv:
            break
        for _ in range(int(w.poll * 10)):
            if stop:
                break
            time.sleep(0.1)
    lock.close()


if __name__ == "__main__":
    main()
