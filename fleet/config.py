"""One config file for every fleet tool: $FLEET_CONFIG or ~/.config/fleet/fleet.toml.

Environment variables override single values: FLEET_BUCKET, FLEET_LEDGER_PREFIX, FLEET_CREDENTIALS,
FLEET_STORE_BACKEND, FLEET_STORE_PATH, FLEET_LANE_HOME, FLEET_LANE_CMD, FLEET_IDLE_DAYS, FLEET_POLL_S,
FLEET_TMUX_SOCKET, FLEET_MAP_BIND, FLEET_MAP_PORT, FLEET_MAP_CREDENTIALS, FLEET_MAP_TOKEN."""

import os
import re
import shlex
import sys
import tomllib

DEFAULT_PROMPT = (
    "You are lane {lane_name}, a long-running lane of the fleet. Request: {request_name}. "
    "Request words: {request_words}. Your items are in the ledger: run `fleet-ledger lane {lane_slug}` and update each with "
    "`fleet-ledger item {lane_slug} <title> --status doing|done|blocked --verdict <text>`. "
    "The moment you start or resume an item, including one that was blocked, set it to doing with "
    "`fleet-ledger item {lane_slug} <title> --status doing`, so the lane map never shows a released block as blocked. "
    "Before you mark an item done, check the work against its done-when, and run any verifier set up on this machine on it. "
    "Whenever you wait on the coordinator for anything, run `fleet-ledger ask {lane_slug} <what you need>` "
    "(add --item <title> when it blocks that item); a wait written only in a verdict reaches no one. "
    "Ask only through `fleet-ledger ask`: this session runs unattended in tmux, so never open a dialog "
    "(AskUserQuestion, plan mode) or wait at any prompt; nobody would answer it. "
    "New messages from the coordinator are typed into this session. "
    "Start any docker container with --label fleet.lane={lane_slug} and remove it when you are done with it."
)

DEFAULT_STALL = (
    "Status check from the coordinator: you have been quiet for {minutes} minutes with open items. "
    "Say what you are waiting on; if a tool or verifier run has hung, stop it and run it again."
)

DEFAULTS = {
    "store": {"backend": "gcs", "bucket": "", "prefix": "ledger/", "credentials": "", "path": ""},
    "lanes": {
        "home": "~/lanes",
        "command": "claude --model opus --effort medium --permission-mode bypassPermissions",
        "idle_days": 3.0,
        "poll_seconds": 10.0,
        "keep_days": 0.0,  # messages older than this are deleted once an hour; 0 keeps them all
        "tmux_socket": "",
        "prompt": DEFAULT_PROMPT,
        "host": "",
        "stall_minutes": 30.0,
        "stall_message": DEFAULT_STALL,
        "path": [],
        "tools": [],
        "models": {},  # [lanes.models]: role -> {model, effort}; checked by lane_models below
        "overrides": {},  # [lanes.overrides.<slug>]: that lane's own command and/or prompt; checked by lane_overrides
        # memory: each lane runs in its own systemd scope lane-<slug>.scope under fleet.slice (lane_watch.scoped)
        "memory_high": "5G",  # one lane is throttled above this
        "memory_max": "6G",  # and its largest process is killed above this
        "memory_high_total": "70%",  # every lane together (fleet.slice, written by install.sh): throttled above this
        "memory_max_total": "75%",  # and killed above this; the rest of the host keeps the remainder
        "pressure_avg60": 10.0,  # memory pressure (PSI some avg60, percent) held this high for a minute is reported
        "container_hours": 4.0,  # running docker containers this old that no live lane owns are reported
    },
    "map": {"bind": "127.0.0.1", "port": 4310, "credentials": "", "token": ""},
}

ENV = {
    "FLEET_STORE_BACKEND": ("store", "backend", str),
    "FLEET_BUCKET": ("store", "bucket", str),
    "FLEET_LEDGER_PREFIX": ("store", "prefix", str),
    "FLEET_CREDENTIALS": ("store", "credentials", str),
    "FLEET_STORE_PATH": ("store", "path", str),
    "FLEET_LANE_HOME": ("lanes", "home", str),
    "FLEET_LANE_CMD": ("lanes", "command", str),
    "FLEET_IDLE_DAYS": ("lanes", "idle_days", float),
    "FLEET_POLL_S": ("lanes", "poll_seconds", float),
    "FLEET_TMUX_SOCKET": ("lanes", "tmux_socket", str),
    "FLEET_STALL_MIN": ("lanes", "stall_minutes", float),
    "FLEET_HOST": ("lanes", "host", str),
    "FLEET_MAP_BIND": ("map", "bind", str),
    "FLEET_MAP_PORT": ("map", "port", int),
    "FLEET_MAP_CREDENTIALS": ("map", "credentials", str),
    "FLEET_MAP_TOKEN": ("map", "token", str),
}


class ConfigError(SystemExit):
    def __init__(self, msg):
        super().__init__("fleet: " + msg)


def path():
    return os.path.expanduser(os.environ.get("FLEET_CONFIG") or "~/.config/fleet/fleet.toml")


def load():
    p = path()
    cfg = {k: dict(v) for k, v in DEFAULTS.items()}
    if os.path.exists(p):
        try:
            with open(p, "rb") as f:
                raw = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            raise ConfigError("%s is not valid TOML: %s" % (p, e)) from None
        for sec, vals in raw.items():
            if sec == "install" and isinstance(vals, dict):
                continue  # read and checked by install.sh only
            if sec not in cfg or not isinstance(vals, dict):
                raise ConfigError("%s: unknown section [%s]" % (p, sec))
            for k, v in vals.items():
                if k not in cfg[sec]:
                    raise ConfigError("%s: unknown key %s.%s" % (p, sec, k))
                cfg[sec][k] = v
    for var, (sec, k, typ) in ENV.items():
        if os.environ.get(var):
            try:
                cfg[sec][k] = typ(os.environ[var])
            except ValueError:
                raise ConfigError("%s=%r is not a %s" % (var, os.environ[var], typ.__name__)) from None
    for sec, vals in cfg.items():
        for k, v in vals.items():
            d = DEFAULTS[sec][k]
            if isinstance(d, float) and isinstance(v, int) and not isinstance(v, bool):
                vals[k] = v = float(v)
            if not isinstance(v, type(d)) or isinstance(v, bool) != isinstance(d, bool):
                raise ConfigError(
                    "%s: %s.%s must be a %s, not %r"
                    % (
                        p,
                        sec,
                        k,
                        {
                            str: "quoted string",
                            int: "whole number",
                            float: "number",
                            list: "list of quoted strings",
                            dict: "table",
                        }.get(type(d), type(d).__name__),
                        v,
                    )
                )
            if isinstance(v, list) and not all(isinstance(x, str) for x in v):
                raise ConfigError("%s: %s.%s must be a list of quoted strings, not %r" % (p, sec, k, v))
    s = cfg["store"]
    if s["backend"] not in ("gcs", "local"):
        raise ConfigError("store.backend must be gcs or local, not %r" % s["backend"])
    if s["backend"] == "gcs" and not s["bucket"]:
        raise ConfigError("store.bucket is not set in %s (or FLEET_BUCKET)" % p)
    if s["backend"] == "local" and not s["path"]:
        raise ConfigError("store.path is not set in %s (or FLEET_STORE_PATH) for backend local" % p)
    if not str(cfg["lanes"]["home"]).strip():
        raise ConfigError("lanes.home is empty in %s (or FLEET_LANE_HOME)" % p)
    pre = s["prefix"]
    if pre.startswith("/") or ".." in pre.split("/") or "\\" in pre:
        raise ConfigError("store.prefix must be a relative folder without '..', not %r" % pre)
    if s["prefix"] and not s["prefix"].endswith("/"):
        s["prefix"] += "/"
    for sec, k in (("store", "credentials"), ("store", "path"), ("lanes", "home"), ("map", "credentials")):
        if cfg[sec][k]:
            cfg[sec][k] = os.path.expanduser(cfg[sec][k])
    L = cfg["lanes"]
    L["path"] = [os.path.expanduser(d) for d in L["path"] if d.strip()]
    for d in L["path"]:
        if ":" in d or not os.path.isabs(d):
            raise ConfigError("lanes.path entries must be absolute folders without ':', not %r" % d)
    if not L["path"] and os.path.isdir(os.path.expanduser(MISE_SHIMS)):
        L["path"] = [os.path.expanduser(MISE_SHIMS)]  # tools from mise reach lanes, whose shells never activate it
    L["models"] = lane_models(L["models"], p)
    L["overrides"] = lane_overrides(L["overrides"], p)
    prompt_error(L["prompt"], "lanes.prompt", p)
    for k in MEMORY_KEYS:
        if not MEMORY.fullmatch(L[k]):
            raise ConfigError(
                '%s: lanes.%s must be empty or a systemd memory size such as "6G", "6144M" or "40%%", not %r'
                % (p, k, L[k])
            )
    return cfg


MISE_SHIMS = "~/.local/share/mise/shims"
# A lane role: the same shape as a lane slug. A model or effort value: one plain word a lane command can take as an
# argument (letters, digits and . _ : / @ + [ ] -), never starting with a dash, so it cannot become another option.
ROLE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,99}")
MODEL_KEYS = ("model", "effort")
# A memory limit as systemd takes it: bytes with an optional K M G T suffix, a percentage of the host's memory, or
# infinity; empty sets none. It reaches a shell command and a unit file, so nothing else passes.
MEMORY = re.compile(r"|\d{1,6}(\.\d{1,3})?[KMGT]?|\d{1,2}(\.\d{1,2})?%|100%|infinity")
MEMORY_KEYS = ("memory_high", "memory_max", "memory_high_total", "memory_max_total")


def role_error(role):
    """Why a lane role is refused, or '' when it is fine."""
    if not isinstance(role, str) or not ROLE.fullmatch(role):
        return "role %r must be lowercase letters, digits and dashes, starting with a letter or digit" % (role,)
    return ""


def value_error(key, v):
    """Why a model or effort value is refused, or '' when it is fine."""
    if not isinstance(v, str) or not VALUE.fullmatch(v):
        return (
            "%s %r must be one word of letters, digits and . _ : / @ + [ ] -, not starting with a dash (at most 100)"
            % (key, v)
        )
    return ""


OVERRIDE_KEYS = ("command", "prompt")
PROMPT_KEYS = ("lane_name", "lane_slug", "request_name", "request_words")
# claude options that take several values: the watcher puts the prompt last, so a command ending in one of these
# would have the prompt read as one more value and the lane would never start
MANY_VALUE_OPTIONS = (
    "--mcp-config",
    "--tools",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--add-dir",
    "--betas",
    "--plugin-dir",
)


def prompt_error(text, where, p):
    try:
        text.format(**{k: "x" for k in PROMPT_KEYS})
    except (KeyError, IndexError, ValueError, AttributeError) as e:
        raise ConfigError(
            "%s: %s can use only {%s} (write a literal brace as {{ or }}): %r" % (p, where, "}, {".join(PROMPT_KEYS), e)
        ) from None


def command_error(text, where, p):
    try:
        words = shlex.split(text)
    except ValueError as e:
        raise ConfigError("%s: %s is not a valid command: %s" % (p, where, e)) from None
    if not words:
        raise ConfigError("%s: %s is empty" % (p, where))
    opts = [w for w in words[1:] if w.startswith("-")]
    if opts and opts[-1].split("=")[0] in MANY_VALUE_OPTIONS and "=" not in opts[-1]:
        raise ConfigError(
            "%s: %s ends with %s, which takes several values, so the lane's prompt would be read as one "
            "of them: move it before a single-value option such as --permission-mode" % (p, where, opts[-1])
        )


def lane_overrides(overrides, p):
    """Checks [lanes.overrides]: each key a lane slug, each value a table of command and/or prompt, each a non-empty
    string. A lane with an override runs its own command (its model and effort still set as for any lane) and gets its
    own start prompt, so one lane can run with fewer tools than the rest."""
    out = {}
    for slug, v in overrides.items():
        e = role_error(slug)
        if e:
            raise ConfigError("%s: lanes.overrides %s" % (p, e.replace("role", "lane", 1)))
        if not isinstance(v, dict) or not v:
            raise ConfigError(
                "%s: lanes.overrides.%s must be a table with command and/or prompt, not %r" % (p, slug, v)
            )
        for k, x in v.items():
            if k not in OVERRIDE_KEYS:
                raise ConfigError("%s: unknown key lanes.overrides.%s.%s (command, prompt)" % (p, slug, k))
            if not isinstance(x, str) or not x.strip():
                raise ConfigError("%s: lanes.overrides.%s.%s must be a non-empty quoted string" % (p, slug, k))
        if "command" in v:
            command_error(v["command"], "lanes.overrides.%s.command" % slug, p)
        if "prompt" in v:
            prompt_error(v["prompt"], "lanes.overrides.%s.prompt" % slug, p)
        out[slug] = dict(v)
    return out


def lane_models(models, p):
    """Checks [lanes.models]: each key a role, each value a table of model and/or effort, each a plain word."""
    out = {}
    for role, v in models.items():
        e = role_error(role)
        if e:
            raise ConfigError("%s: lanes.models %s" % (p, e))
        if not isinstance(v, dict):
            raise ConfigError("%s: lanes.models.%s must be a table with model and/or effort, not %r" % (p, role, v))
        for k, x in v.items():
            if k not in MODEL_KEYS:
                raise ConfigError("%s: unknown key lanes.models.%s.%s (model, effort)" % (p, role, k))
            e = value_error(k, x)
            if e:
                raise ConfigError("%s: lanes.models.%s.%s" % (p, role, e))
        if not v:
            raise ConfigError("%s: lanes.models.%s sets neither model nor effort" % (p, role))
        out[role] = dict(v)
    return out


def lane_bin():
    """Commands that replace a tool in lane sessions only; install.sh fills it."""
    return os.path.expanduser("~/.local/share/fleet/lane-bin")


def lane_path(cfg, base=None):
    """The PATH a lane session gets: the lane bin folder (its gh is fleet-gh), lanes.path, then this process's PATH, each
    folder once."""
    base = os.environ.get("PATH", "") if base is None else base
    guarded = [lane_bin()] if os.path.exists(os.path.join(lane_bin(), "gh")) else []
    out = []
    for d in guarded + cfg["lanes"]["path"] + base.split(":"):
        if d and d not in out:
            out.append(d)
    return ":".join(out)


def state_dir():
    d = os.path.join(os.path.expanduser(os.environ.get("XDG_STATE_HOME") or "~/.local/state"), "fleet")
    os.makedirs(d, exist_ok=True)
    return d


if __name__ == "__main__":
    import json

    json.dump(load(), sys.stdout, indent=1)
