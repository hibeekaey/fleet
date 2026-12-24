#!/usr/bin/env bash
# Fleet installer: one config file in, a working fleet machine out. Safe to run again; a second run changes nothing.
#   ./install.sh [--config FILE] [--check] [--skip-cloud] [--cloud-only]
# --config FILE   config to install (default: the installed one, $FLEET_CONFIG or ~/.config/fleet/fleet.toml)
# --check         validate the config and report, change nothing
# --skip-cloud    do not create or check cloud resources even when install.manage_cloud is true
# --cloud-only    create the cloud resources only (bucket, rule, accounts, keys); no tools or services
# Exit codes: 0 done, 2 bad config or missing prerequisite, 1 a step failed, 4 installed but lanes cannot run yet (sign in).
# The config and every prerequisite are checked before anything changes (a machine without Python 3.11+ gets a
# throwaway copy in a temporary folder, removed on exit, to read the config).
set -euo pipefail
umask 077
export PYTHONDONTWRITEBYTECODE=1   # reading the config from the package folder must not write __pycache__ into it

PKG_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TARGET=${FLEET_CONFIG:-$HOME/.config/fleet/fleet.toml}
SRC=""; CHECK=0; SKIP_CLOUD=0; CLOUD_ONLY=0
CHANGES=0

say()  { printf 'fleet-install: %s\n' "$*"; }
did()  { CHANGES=$((CHANGES + 1)); printf 'fleet-install: changed: %s\n' "$*"; }
ok()   { printf 'fleet-install: ok: %s\n' "$*"; }
die()  { printf 'fleet-install: error: %s\n' "$1" >&2; exit "${2:-1}"; }
bad()  { die "$1" 2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --config) [ $# -ge 2 ] || bad "--config needs a file"; SRC=$2; shift 2 ;;
    --config=*) SRC=${1#--config=}; shift ;;
    --check) CHECK=1; shift ;;
    --skip-cloud) SKIP_CLOUD=1; shift ;;
    --cloud-only) CLOUD_ONLY=1; shift ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) bad "unknown option $1 (see --help)" ;;
  esac
done
[ "$SKIP_CLOUD$CLOUD_ONLY" = "11" ] && bad "--skip-cloud and --cloud-only together do nothing"
[ "$(id -u)" = 0 ] && bad "run as the user the fleet will run as, not root (the installer uses sudo only for system packages)"
[ -f "$PKG_DIR/pyproject.toml" ] && [ -d "$PKG_DIR/fleet" ] || bad "install.sh must sit in the fleet package folder (pyproject.toml and fleet/ beside it)"

# ---- python for reading the config (stdlib only), before anything is changed ----
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then PY=$(command -v "$c"); break; fi
done

ensure_uv() {
  if command -v uv >/dev/null 2>&1; then return; fi
  [ -x "$HOME/.local/bin/uv" ] && { export PATH="$HOME/.local/bin:$PATH"; return; }
  command -v curl >/dev/null 2>&1 || bad "curl is needed to install uv (https://docs.astral.sh/uv/)"
  say "installing uv from astral.sh (official installer)"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh >/dev/null || die "uv install failed"
  export PATH="$HOME/.local/bin:$PATH"
  did "uv installed"
}
if [ -z "$PY" ]; then   # a throwaway uv and Python just to read the config, removed on exit
  command -v curl >/dev/null 2>&1 || bad "python 3.11 or newer, or curl to fetch one, is needed to read the config"
  BOOT=$(mktemp -d); trap 'rm -rf "$BOOT"' EXIT
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$BOOT" UV_NO_MODIFY_PATH=1 sh >/dev/null 2>&1 || die "could not fetch uv to read the config"
  UV_PYTHON_INSTALL_DIR=$BOOT/py UV_CACHE_DIR=$BOOT/cache "$BOOT/uv" python install 3.12 >/dev/null 2>&1 || die "uv could not fetch python 3.12"
  PY=$(UV_PYTHON_INSTALL_DIR=$BOOT/py UV_CACHE_DIR=$BOOT/cache "$BOOT/uv" python find --managed-python 3.12) || die "uv could not find its python"
fi

# ---- config: copy in, then validate everything and report every problem at once ----
CFG=$TARGET
if [ -n "$SRC" ]; then
  [ -f "$SRC" ] || bad "config file $SRC does not exist (start from fleet.example.toml)"
  if [ "$CHECK" = 1 ]; then CFG=$SRC; fi
else
  [ -f "$TARGET" ] || bad "no config at $TARGET; copy fleet.example.toml, fill it in and pass --config FILE"
fi

read_config() {
  FLEET_CONFIG="$1" PYTHONPATH="$PKG_DIR" "$PY" - "$CLOUD_ONLY" "$SKIP_CLOUD" "$TARGET" <<'PYEOF'
import os, re, shlex, sys, tomllib
cloud_only, skip_cloud, target = sys.argv[1] == "1", sys.argv[2] == "1", sys.argv[3]
from fleet import config
errs = []
for var in config.ENV: os.environ.pop(var, None)   # the services read only the file, so the installer does too
try:
    with open(config.path(), "rb") as f: rawall = tomllib.load(f)
except tomllib.TOMLDecodeError as e:
    print("ERR " + shlex.quote("%s is not valid TOML: %s" % (config.path(), e))); sys.exit(0)
try:
    cfg = config.load()
except (SystemExit, Exception) as e:
    errs.append(str(e.code).removeprefix("fleet: ") if isinstance(e, SystemExit) else "a config value has the wrong type (%s: %s)" % (type(e).__name__, e))
    cfg = {k: dict(v) for k, v in config.DEFAULTS.items()}
    for sec, vals in rawall.items():
        if sec == "install": continue
        if sec not in cfg or not isinstance(vals, dict): m_ = "unknown section [%s]" % sec
        else:
            for k in vals:
                if k not in cfg[sec]:
                    m_ = "unknown key %s.%s" % (sec, k)
                    if not any(e.endswith(m_) for e in errs): errs.append(m_)
            continue
        if not any(e.endswith(m_) for e in errs): errs.append(m_)
    for sec, vals in rawall.items():
        if sec in cfg and isinstance(vals, dict):
            cfg[sec].update({k: v for k, v in vals.items() if k in cfg[sec]})
    for sec, k in (("store", "credentials"), ("map", "credentials"), ("lanes", "home")):
        if isinstance(cfg[sec][k], str) and cfg[sec][k]: cfg[sec][k] = os.path.expanduser(cfg[sec][k])
# every value has the type its default has, whether or not the core loader complained
for sec, vals in cfg.items():
    for k, v in vals.items():
        d = config.DEFAULTS[sec][k]; want = type(d)
        if want is float and isinstance(v, int) and not isinstance(v, bool): continue
        if not isinstance(v, want) or isinstance(v, bool) != isinstance(d, bool):
            m_ = "%s.%s must be a %s, not %r" % (sec, k, {str: "quoted string", int: "whole number", float: "number"}.get(want, want.__name__), v)
            if m_ not in errs: errs.append(m_)
            vals[k] = d
raw = rawall.get("install", {})
if not isinstance(raw, dict): errs.append("[install] must be a table"); raw = {}
inst = {"roles": ["coordinator"], "manage_cloud": False, "project": "", "location": "US",
        "service_account": "fleet-agent", "map_service_account": "", "retention_days": 1}
for k, v in raw.items():
    if k not in inst: errs.append("unknown key install.%s" % k)
    else: inst[k] = v
roles = inst["roles"]
if not isinstance(roles, list) or not roles: errs.append("install.roles must list one or more of coordinator, lanes, map"); roles = []
else:
    for r in roles:
        if r not in ("coordinator", "lanes", "map"): errs.append("install.roles: unknown role %r (coordinator, lanes, map)" % (r,))
    roles = [r for r in roles if isinstance(r, str) and r in ("coordinator", "lanes", "map")]
if not isinstance(inst["manage_cloud"], bool):
    errs.append("install.manage_cloud must be true or false without quotes, not %r" % (inst["manage_cloud"],)); inst["manage_cloud"] = False
if isinstance(inst["retention_days"], bool) or not isinstance(inst["retention_days"], int) or inst["retention_days"] < 1:
    errs.append("install.retention_days must be a whole number of days, 1 or more, not %r" % (inst["retention_days"],)); inst["retention_days"] = 1
for k in ("project", "location", "service_account", "map_service_account"):
    if not isinstance(inst[k], str): errs.append("install.%s must be a quoted string" % k); inst[k] = ""
s, L, m = cfg["store"], cfg["lanes"], cfg["map"]
gcs = s["backend"] == "gcs"
cloud = gcs and inst["manage_cloud"] and not skip_cloud
if cloud_only and not cloud:
    errs.append("--cloud-only needs store.backend = \"gcs\" and install.manage_cloud = true")
if gcs and not s["bucket"]:
    if not any("store.bucket" in e for e in errs): errs.append("store.bucket is not set (the Cloud Storage bucket that holds the ledger)")
elif gcs and "." in s["bucket"]:
    errs.append("store.bucket %r has a dot; dotted names need Google domain verification, so use letters, digits, - and _ only" % (s["bucket"],))
elif gcs and (not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]", s["bucket"]) or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", s["bucket"]) or s["bucket"].startswith("goog") or "google" in s["bucket"] or "g00gle" in s["bucket"]):
    errs.append("store.bucket %r is not a valid bucket name (lowercase letters, digits, - _ .; 3 to 63 long; not an IP address; no google)" % (s["bucket"],))
if cloud:
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", str(inst["project"])):
        errs.append("install.project is not set (the Google Cloud project id that will own the bucket)" if not inst["project"]
                    else "install.project %r is not a valid project id" % inst["project"])
    for k in ("service_account", "map_service_account"):
        v = inst[k]
        if v and not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", v):
            errs.append("install.%s %r is not a valid account id (6 to 30 lowercase letters, digits, -)" % (k, v))
    if not inst["service_account"]: errs.append("install.service_account is not set")
    if inst["map_service_account"] and inst["map_service_account"] == inst["service_account"]:
        errs.append("install.map_service_account must differ from install.service_account (the map's account is read only)")
    if inst["map_service_account"] and not m["credentials"]:
        errs.append("install.map_service_account is set but map.credentials is empty (where its key is written)")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{1,40}", str(inst["location"])):
        errs.append("install.location %r is not a bucket location (e.g. US, EU, europe-west2)" % inst["location"])
    if s["prefix"].startswith(("logs/", "meta/")):
        errs.append("store.prefix %r would sit under logs/ or meta/, which the retention rule deletes; use e.g. \"ledger/\"" % s["prefix"])
if gcs and not cloud_only:
    made = {s["credentials"]} if cloud else set()   # keys the installer will create
    if cloud and inst["map_service_account"]: made.add(m["credentials"])
    for v in sorted(x for x in made if x and os.path.isabs(x) and not os.path.isfile(x)):
        d = os.path.dirname(v)
        while not os.path.exists(d): d = os.path.dirname(d)
        if not (os.path.isdir(d) and os.access(d, os.W_OK | os.X_OK)):
            errs.append("the key %s cannot be written by %s (nearest existing folder: %s)" % (v, os.environ.get("USER", "this user"), d))
    for k, v in (("store.credentials", s["credentials"]), ("map.credentials", m["credentials"])):
        if v and v not in made and not os.path.isfile(v):
            errs.append("%s points at %s, which does not exist (copy the key there%s)" % (k, v, "" if cloud else ", or set install.manage_cloud = true"))
for k, v in (("store.credentials", s["credentials"]), ("map.credentials", m["credentials"]), ("store.path", s["path"]), ("lanes.home", L["home"])):
    if v and not os.path.isabs(v): errs.append("%s %r must be an absolute path or start with ~/ (services do not run in this folder)" % (k, v))
if cloud and "map" in roles and not inst["map_service_account"]:
    errs.append("the map role needs install.map_service_account (and map.credentials) so the map runs with a read-only key")
if cloud and re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", str(inst["project"])):
    for acct, v in ((inst["service_account"], s["credentials"]), (inst["map_service_account"], m["credentials"])):
        if acct and v and os.path.isfile(v):
            try:
                import json; kd = json.load(open(v)); who = kd.get("client_email", "")
                if kd.get("type") != "service_account" or not str(kd.get("private_key", "")).startswith("-----BEGIN") or not kd.get("private_key_id"):
                    errs.append("%s is not a complete service-account key (type, private_key_id and private_key are needed); move it away and run again" % v); continue
            except Exception: who = ""
            want = "%s@%s.iam.gserviceaccount.com" % (acct, inst["project"])
            if who != want: errs.append("%s holds a key for %r, not %s; move it away and run again" % (v, who or "nothing readable", want))
if cloud and inst["map_service_account"] and m["credentials"] and os.path.abspath(m["credentials"]) == os.path.abspath(s["credentials"] or "-"):
    errs.append("map.credentials and store.credentials are the same file; the map's read-only key needs its own path")
if "map" in roles and not cloud_only and m.get("bind") not in ("127.0.0.1", "::1", "localhost") and not m.get("token"):
    errs.append("map.bind %r is not loopback: set map.token to expose the map" % (m.get("bind"),))
if gcs and not s["credentials"]:
    # services see only gcloud's ADC file or a cloud VM's attached account, never this shell's environment
    adc = os.path.isfile(os.path.expanduser("~/.config/gcloud/application_default_credentials.json"))
    if not adc:
        import urllib.request
        try:
            urllib.request.urlopen(urllib.request.Request("http://169.254.169.254/computeMetadata/v1/project/project-id", headers={"Metadata-Flavor": "Google"}), timeout=2).read(); adc = True
        except Exception: pass
    if not adc:
        errs.append("store.credentials is empty and this machine has no Application Default Credentials; set store.credentials to a key file"
                    + (" (install.manage_cloud creates it)" if inst["manage_cloud"] else "") + ", run gcloud auth application-default login, or run on a cloud VM with an attached service account")
if ("lanes" in roles or "map" in roles) and not cloud_only:
    for what, v in (("the config path", target), ("the home folder", os.path.expanduser("~"))):
        if re.search(r"[\s%\\\"'$`]", v): errs.append("%s %s has a space, %%, backslash, quote, $ or `, which systemd units cannot take as written" % (what, v))
if "lanes" in roles and not cloud_only:
    try:
        if not shlex.split(str(L["command"])): errs.append("lanes.command is empty")
    except ValueError as e: errs.append("lanes.command has unbalanced quotes: %s" % e)
if "map" in roles and not cloud_only:
    if not isinstance(m["port"], int) or not 0 < m["port"] < 65536: errs.append("map.port must be 1 to 65535")
for sec, vals in cfg.items():
    for k, v in vals.items():
        if isinstance(v, str) and re.search(r"[\r\n\x00-\x08\x0b-\x1f]", v) and not (sec == "lanes" and k == "prompt"):
            errs.append("%s.%s contains a line break or control character" % (sec, k))
for k, v in inst.items():
    if isinstance(v, str) and re.search(r"[\x00-\x1f]", v): errs.append("install.%s contains a line break or control character" % k)
if s["backend"] == "local" and s["path"] and os.path.isabs(s["path"]) and not cloud_only:
    d = s["path"]
    while not os.path.exists(d): d = os.path.dirname(d)
    if not (os.path.isdir(d) and os.access(d, os.W_OK | os.X_OK)): errs.append("store.path %s is not writable by %s (nearest existing folder: %s)" % (s["path"], os.environ.get("USER", "this user"), d))
if "lanes" in roles and not cloud_only and not any(e.startswith("lanes.command") for e in errs):
    import shutil
    c0 = (shlex.split(str(L["command"])) or [""])[0]; w = shutil.which(c0) if c0 else None
    if w and re.search(r"[\s%]", os.path.dirname(os.path.abspath(w))):
        errs.append("lanes.command %s lives in a folder with a space or %%, which a systemd PATH cannot hold; link it from a plain folder" % w)
lane_dirs = [d for d in L.get("path", []) if isinstance(d, str)] if isinstance(L.get("path"), list) else []
lane_tools = [t for t in L.get("tools", []) if isinstance(t, str)] if isinstance(L.get("tools"), list) else []
for d in lane_dirs:
    if re.search(r"[\s%\\\"'$`]", d): errs.append("lanes.path folder %r has a space, %%, backslash, quote, $ or `, which a systemd PATH cannot hold" % d)
for t in lane_tools:
    if not re.fullmatch(r"[A-Za-z0-9._+-]+", t): errs.append("lanes.tools entry %r is not a plain command name" % t)
for e in errs: print("ERR " + shlex.quote(e))
out = dict(BACKEND=s["backend"], BUCKET=s["bucket"], PREFIX=s["prefix"], CREDS=s["credentials"], STORE_PATH=s["path"],
           LANE_HOME=L["home"], LANE_CMD0=((lambda c: (shlex.split(c) or [""])[0])(str(L["command"])) if not errs else ""), MAP_PORT=str(m["port"]), MAP_CREDS=m["credentials"],
           LANE_PATH=":".join(lane_dirs), LANE_TOOLS=" ".join(lane_tools),
           MEM_HIGH=str(L["memory_high"]), MEM_MAX=str(L["memory_max"]), MEM_HIGH_TOTAL=str(L["memory_high_total"]), MEM_MAX_TOTAL=str(L["memory_max_total"]),
           ROLES=" ".join(roles), CLOUD="1" if cloud else "0", PROJECT=str(inst["project"]),
           LOCATION=str(inst["location"]), SA=inst["service_account"], MAP_SA=inst["map_service_account"], RETAIN=str(inst["retention_days"]))
for k, v in out.items(): print("C_%s=%s" % (k, shlex.quote(str(v))))
PYEOF
}

OUT=$(read_config "${SRC:-$CFG}") || die "could not read the config"
ERRS=$(printf '%s\n' "$OUT" | sed -n 's/^ERR //p')
if [ -n "$ERRS" ]; then
  printf 'fleet-install: error: the config %s has problems:\n' "${SRC:-$CFG}" >&2
  printf '%s\n' "$OUT" | grep '^ERR ' | while IFS= read -r l; do eval "printf '  - %s\n' ${l#ERR }" >&2; done
  exit 2
fi
eval "$(printf '%s\n' "$OUT" | grep '^C_')"
has_role() { case " $C_ROLES " in *" $1 "*) return 0 ;; esac; return 1; }
# the PATH the services and lane sessions get: lanes.path, the tools folder ($1), the folders of the lane command and
# its usual helpers as found now, then the system folders
lane_env_path() {
  local out="" d c p
  add() { case "$1" in /*) case ":$out:" in *":$1:"*) ;; *) out=${out:+$out:}$1 ;; esac ;; esac; }
  IFS=: read -ra _lp <<< "$C_LANE_PATH"; for d in "${_lp[@]}"; do add "$d"; done
  add "$1"
  for c in "$C_LANE_CMD0" tmux git codex node; do
    [ -n "$c" ] || continue; p=$(command -v "$c" 2>/dev/null || true)
    case "$p" in *[[:space:]%]*) continue ;; /*) add "$(dirname "$p")" ;; esac
  done
  for d in /usr/local/bin /usr/bin /bin; do add "$d"; done
  printf '%s' "$out"
}

if [ "$C_CLOUD" = 1 ]; then
  command -v gcloud >/dev/null 2>&1 || bad "install.manage_cloud is true but gcloud is not installed (https://cloud.google.com/sdk/docs/install), or pass --skip-cloud"
  ACCT=$(gcloud auth list --filter=status:ACTIVE --format='value(account)' 2>/dev/null | head -n1 || true)
  [ -n "$ACCT" ] || bad "gcloud is not signed in; run: gcloud auth login"
  gc() { gcloud --quiet --project "$C_PROJECT" "$@"; }
  PNUM=$(gcloud --quiet projects describe "$C_PROJECT" --format='value(projectNumber)' 2>/dev/null) || bad "$ACCT cannot read project $C_PROJECT (check install.project)"
  BUCKET_NEW=0
  if err=$(gcloud --quiet --project "$C_PROJECT" storage buckets describe "gs://$C_BUCKET" --format='value(project_number)' 2>&1); then
    [ "$err" = "$PNUM" ] || bad "gs://$C_BUCKET belongs to project number $err, not $C_PROJECT ($PNUM); pick another store.bucket or fix install.project"
  else
    case "$err" in
      *404*|*"not found"*|*"NotFound"*) BUCKET_NEW=1 ;;
      *403*|*"does not have"*|*denied*) bad "gs://$C_BUCKET exists but $ACCT cannot read it (bucket names are global; pick another store.bucket, or get access)" ;;
      *) die "could not check gs://$C_BUCKET: $err" ;;
    esac
  fi
fi
# meta/ and logs/ are scratch: deleted retention_days after creation; the ledger prefix is never touched by a rule
lifecycle_plan() {
  local cur
  cur=$([ "$BUCKET_NEW" = 1 ] && echo "{}" || gc storage buckets describe "gs://$C_BUCKET" --format='json(lifecycle_config)') || die "could not read the bucket's lifecycle rules"
  RULE=$(printf '%s' "$cur" | "$PY" -c '
import json, sys
days = int(sys.argv[1]); txt = sys.stdin.read().strip(); cur = ((json.loads(txt) if txt else {}) or {}).get("lifecycle_config") or {}
rules = cur.get("rule", [])
want = {"action": {"type": "Delete"}, "condition": {"age": days, "matchesPrefix": ["logs/", "meta/"]}}
def ours(r): return r.get("action", {}).get("type") == "Delete" and any(p in ("logs/", "meta/") for p in r.get("condition", {}).get("matchesPrefix", []))
mine = [r for r in rules if ours(r)]
led = sys.argv[2]
def live(c): return c.get("isLive", True) is not False and not set(c) & {"numNewerVersions", "daysSinceNoncurrentTime", "noncurrentTimeBefore"}
def reaches(c):
    px = c.get("matchesPrefix")
    if not live(c): return False
    if not px: return True
    if not led: return any(not p.startswith(("logs/", "meta/")) for p in px)   # ledger at the bucket root
    return any(led.startswith(p) or p.startswith(led) for p in px)
hit = [r for r in rules if r.get("action", {}).get("type") == "Delete" and reaches(r.get("condition", {}))]
if hit: print("LEDGER " + json.dumps(hit)); sys.exit(0)
if mine == [want]: print("SAME")
else:
    keep = []
    for r in rules:
        if r in mine:
            rest = [p for p in r["condition"]["matchesPrefix"] if p not in ("logs/", "meta/")]
            if not rest or r == want: continue
            r = json.loads(json.dumps(r)); r["condition"]["matchesPrefix"] = rest
        keep.append(r)
    print(json.dumps({"rule": keep + [want]}))' "$C_RETAIN" "$C_PREFIX") || die "could not read the lifecycle rules"
  case "$RULE" in LEDGER*) bad "gs://$C_BUCKET has a lifecycle rule that deletes objects under the ledger prefix $C_PREFIX: ${RULE#LEDGER }; remove it or pick another store.prefix" ;; esac
}
if [ "$C_CLOUD" = 1 ]; then lifecycle_plan; fi
# ---- preflight: every prerequisite is checked here, before anything is changed ----
if [ "$CLOUD_ONLY" != 1 ]; then
  if has_role lanes || has_role map; then
    command -v systemctl >/dev/null 2>&1 || bad "the lanes and map roles run as systemd user services; this machine has no systemd"
    export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
    systemctl --user show-environment >/dev/null 2>&1 || bad "no systemd user manager for $(id -un); sign in through a normal login (ssh) or run: sudo loginctl enable-linger $(id -un)"
    command -v loginctl >/dev/null 2>&1 || bad "loginctl (systemd-logind) is needed so services keep running after logout"
  fi
  if has_role lanes && ! command -v tmux >/dev/null 2>&1; then
    { sudo -n true 2>/dev/null && { command -v apt-get || command -v dnf; } >/dev/null; } || bad "tmux is needed; install it (for example: sudo apt-get install tmux), then run this again"
  fi
  if has_role lanes && [ "$C_LANE_CMD0" != claude ] && ! command -v "$C_LANE_CMD0" >/dev/null 2>&1; then
    bad "lanes.command starts with $C_LANE_CMD0, which is not on PATH"
  fi
  # a lane shell does not read your profile (no mise, nvm or asdf activation): its tools must resolve on the PATH the
  # watcher gives it, which is lanes.path and then the service PATH below
  if has_role lanes; then
    LANE_ENV_PATH=$(lane_env_path "$HOME/.local/bin")
    for t in $C_LANE_TOOLS; do
      (PATH=$LANE_ENV_PATH; command -v "$t" >/dev/null 2>&1) || bad "lanes.tools has $t, which a lane cannot find on its PATH ($LANE_ENV_PATH); add the folder that holds it to lanes.path"
    done
  fi
  # each lane runs in its own systemd scope under fleet.slice; a limit the kernel would not enforce protects nothing
  if has_role lanes && [ -n "$C_MEM_HIGH$C_MEM_MAX" ]; then
    NOMEM='or set lanes.memory_high and lanes.memory_max to "" to run lanes without limits'
    command -v systemd-run >/dev/null 2>&1 || bad "lanes.memory_high and lanes.memory_max need systemd-run, $NOMEM"
    GOT=$(systemd-run --user --scope --quiet --collect --slice=fleet.slice -p OOMPolicy=continue -p "MemoryHigh=${C_MEM_HIGH:-infinity}" -p "MemoryMax=${C_MEM_MAX:-infinity}" \
      -- sh -c 'cat "/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/memory.max"' 2>&1) || bad "systemd-run cannot start a lane scope with its memory limits ($GOT), $NOMEM"
    if [ -n "$C_MEM_MAX" ] && ! [ "$GOT" -gt 0 ] 2>/dev/null; then
      bad "a lane scope's memory.max reads '$GOT', so lanes.memory_max would not hold: the memory controller is not delegated to $(id -un)'s systemd (Delegate= on user@.service), $NOMEM"
    fi
  fi
  if ! command -v uv >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/uv" ] || { has_role lanes && [ "$C_LANE_CMD0" = claude ] && ! command -v claude >/dev/null 2>&1; }; then
    command -v curl >/dev/null 2>&1 || bad "curl is needed to install uv and Claude Code"
  fi
fi
CLAUDE_SETTINGS=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json
if [ "$CLOUD_ONLY" != 1 ] && [ -f "$CLAUDE_SETTINGS" ] && ! "$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(not isinstance(d, dict))' "$CLAUDE_SETTINGS" 2>/dev/null; then
  bad "$CLAUDE_SETTINGS is not a JSON object; fix it so the coordinator hook and lane guard can be added or removed"
fi
if has_role map && [ "$C_BACKEND" = gcs ] && [ -z "$C_MAP_CREDS" ]; then say "note: the map reads with store.credentials, which can also write; set map.credentials to a read-only key"; fi
NEED_LINGER=0
if [ "$CLOUD_ONLY" != 1 ] && { has_role lanes || has_role map; } && [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != yes ]; then NEED_LINGER=1; fi
[ "$CHECK" = 1 ] && [ "$NEED_LINGER" = 1 ] && say "note: linger is off; the install turns it on first (loginctl enable-linger, or sudo -n), and stops before any other change if it cannot"
if [ "$CHECK" = 1 ]; then ok "config ${SRC:-$CFG} is valid (roles: $C_ROLES; store: $C_BACKEND${C_BUCKET:+ gs://$C_BUCKET}; cloud setup: $([ "$C_CLOUD" = 1 ] && echo on || echo off))"; exit 0; fi

# ---- linger first: the one prerequisite that can only be proved by doing it; a refusal leaves nothing else changed ----
if [ "$NEED_LINGER" = 1 ]; then
  loginctl enable-linger "$(id -un)" 2>/dev/null || sudo -n loginctl enable-linger "$(id -un)" 2>/dev/null \
    || bad "services must keep running after logout; run: sudo loginctl enable-linger $(id -un)"
  did "linger on: services keep running after logout"
fi

# ---- cloud: bucket, retention rule, service accounts, bucket roles, keys ----
gc() { gcloud --quiet --project "$C_PROJECT" "$@"; }
key_for() { # account-id key-path
  local email=$1@$C_PROJECT.iam.gserviceaccount.com path=$2
  [ -n "$path" ] || return 0
  if [ -s "$path" ]; then
    local who; who=$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("client_email",""))' "$path" 2>/dev/null || true)
    [ "$who" = "$email" ] || die "$path holds a key for '${who:-nothing readable}', not $email; move it away and run again"
    if [ "$(stat -c %a "$path")" != 600 ]; then chmod 600 "$path"; did "key $path made readable by its owner only"; fi
    ok "key for $1 at $path (kept; delete it to make a new one)"; return
  fi
  mkdir -p "$(dirname "$path")"
  local err
  if ! err=$(gc iam service-accounts keys create "$path" --iam-account "$email" 2>&1); then
    rm -f "$path"
    case "$err" in *disableServiceAccountKeyCreation*) die "the organization blocks service-account keys; leave the credentials path empty and use Application Default Credentials (an attached service account on a VM)" ;; esac
    die "could not create a key for $email: $err"
  fi
  chmod 600 "$path"; did "key for $1 written to $path"
}
account() { # account-id display-name
  local email=$1@$C_PROJECT.iam.gserviceaccount.com
  if gc iam service-accounts describe "$email" --format='value(email)' >/dev/null 2>&1; then ok "service account $email"
  else gc iam service-accounts create "$1" --display-name "$2" >/dev/null || die "could not create service account $email"; did "service account $email created"; fi
}
bucket_role() { # account-id role
  local member=serviceAccount:$1@$C_PROJECT.iam.gserviceaccount.com
  local pol; pol=$(gc storage buckets get-iam-policy "gs://$C_BUCKET" --format=json) || die "could not read the bucket's access policy"
  if printf '%s' "$pol" | "$PY" -c 'import json,sys; p=json.load(sys.stdin); sys.exit(0 if any(b.get("role")==sys.argv[1] and sys.argv[2] in b.get("members",[]) and not b.get("condition") for b in p.get("bindings",[])) else 1)' "$2" "$member"; then
    ok "$member has $2 on gs://$C_BUCKET"; return
  fi
  local i
  for i in 1 2 3 4 5 6; do   # a new account can take a few seconds to be visible to IAM
    if gc storage buckets add-iam-policy-binding "gs://$C_BUCKET" --member "$member" --role "$2" >/dev/null 2>&1; then did "$member given $2 on gs://$C_BUCKET"; return; fi
    sleep $((i * 2))
  done
  die "could not give $member the role $2 on gs://$C_BUCKET"
}
cloud_setup() {
  if [ "$BUCKET_NEW" = 0 ]; then ok "bucket gs://$C_BUCKET in $C_PROJECT"
  else
    gc storage buckets create "gs://$C_BUCKET" --location "$C_LOCATION" --uniform-bucket-level-access --public-access-prevention >/dev/null \
      || die "could not create gs://$C_BUCKET in $C_PROJECT"
    did "bucket gs://$C_BUCKET created in $C_LOCATION"
  fi
  local rule=$RULE
  if [ "$rule" = SAME ]; then ok "retention rule: meta/ and logs/ deleted after $C_RETAIN day(s)"
  else
    local f; f=$(mktemp); printf '%s\n' "$rule" > "$f"
    gc storage buckets update "gs://$C_BUCKET" --lifecycle-file="$f" >/dev/null || { rm -f "$f"; die "could not set the retention rule"; }
    rm -f "$f"; did "retention rule set: meta/ and logs/ deleted after $C_RETAIN day(s) (earlier rules on those folders replaced; other folders and rules kept)"
  fi
  account "$C_SA" "Fleet agent"
  bucket_role "$C_SA" roles/storage.objectAdmin
  key_for "$C_SA" "$C_CREDS"
  if [ -n "$C_MAP_SA" ]; then
    account "$C_MAP_SA" "Fleet lane map (read only)"
    bucket_role "$C_MAP_SA" roles/storage.objectViewer
    key_for "$C_MAP_SA" "$C_MAP_CREDS"
  fi
}
if [ "$C_CLOUD" = 1 ]; then cloud_setup; else ok "cloud setup off (store: $C_BACKEND)"; fi
# the config is installed after the cloud steps and after the tools proved they can read the store with it,
# so a cloud refusal or a key without bucket access leaves the installed config, hook and services unchanged
install_config() {
  if [ -n "$SRC" ] && ! { [ -f "$TARGET" ] && cmp -s "$SRC" "$TARGET"; }; then
    mkdir -p "$(dirname "$TARGET")"
    if [ -f "$TARGET" ]; then install -m 600 "$TARGET" "$TARGET.bak-$(date -u +%Y%m%dT%H%M%SZ)"; say "kept the old config as $TARGET.bak-*"; fi
    install -m 600 "$SRC" "$TARGET"
    did "config installed at $TARGET"
  else
    if [ "$(stat -c %a "$TARGET")" != 600 ]; then chmod 600 "$TARGET"; did "config $TARGET made readable by its owner only"; fi
    ok "config at $TARGET"
  fi
}
if [ "$CLOUD_ONLY" = 1 ]; then install_config; say "done (cloud only), $CHANGES change(s)"; exit 0; fi

# ---- system packages: tmux for lanes ----
sys_install() { # package
  if sudo -n true 2>/dev/null; then
    if command -v apt-get >/dev/null; then sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$1" >/dev/null 2>&1 || { sudo -n apt-get update -qq >/dev/null && sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$1" >/dev/null; }
    elif command -v dnf >/dev/null; then sudo -n dnf install -y -q "$1" >/dev/null
    else bad "install $1 with your package manager, then run this again"; fi
  else bad "$1 is needed; install it (for example: sudo apt-get install $1), then run this again"; fi
}
if has_role lanes && ! command -v tmux >/dev/null 2>&1; then sys_install tmux || die "tmux install failed"; did "tmux installed"; fi

# ---- the fleet tools, as one uv tool, reinstalled only when the package changed ----
ensure_uv
STATE=${XDG_STATE_HOME:-$HOME/.local/state}/fleet; mkdir -p "$STATE"
PKG_SUM=$(cd "$PKG_DIR" && { echo pyproject.toml; find fleet -type f -name '*.py'; } | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -d' ' -f1)
BIN=$(uv tool dir --bin)
if [ -x "$BIN/fleet-ledger" ] && [ "$(cat "$STATE/package.sha256" 2>/dev/null)" = "$PKG_SUM" ]; then ok "fleet tools in $BIN"
else
  # an older hand-written fleet-store (an rclone wrapper) in the same folder would stop uv: keep it aside
  if [ -e "$BIN/fleet-store" ] && ! [ -L "$BIN/fleet-store" ]; then
    mv "$BIN/fleet-store" "$BIN/fleet-store.pre-fleet" && did "the old $BIN/fleet-store moved to fleet-store.pre-fleet"
  fi
  uv tool install --quiet --reinstall --python '>=3.11' "$PKG_DIR" >/dev/null 2>&1 || uv tool install --reinstall --python '>=3.11' "$PKG_DIR" || die "uv could not install the fleet package"
  printf '%s\n' "$PKG_SUM" > "$STATE/package.sha256"; did "fleet tools installed in $BIN"; PKG_CHANGED=1
fi
case ":$PATH:" in *":$BIN:"*) ;; *) say "add $BIN to PATH in your shell profile to run fleet-ledger by name"; export PATH="$BIN:$PATH" ;; esac

# ---- proof: the tools read the store with the new config, before the config, hook or services change ----
if ! SHOW=$(FLEET_CONFIG=${SRC:-$TARGET} "$BIN/fleet-ledger" show 2>&1); then die "the fleet tools could not read the store with ${SRC:-$TARGET} (nothing else was changed): $SHOW"; fi
ok "store reachable ($(printf '%s\n' "$SHOW" | grep -c . || true) request and lane record(s))"
if ! LS=$(FLEET_CONFIG=${SRC:-$TARGET} "$BIN/fleet-store" ls "${C_PREFIX}messages" 2>&1); then die "fleet-store could not list ${C_PREFIX}messages with ${SRC:-$TARGET} (nothing else was changed): $LS"; fi
ok "fleet-store lists ${C_PREFIX}messages ($(printf '%s\n' "$LS" | grep -c . || true) message(s))"
install_config

# ---- the coordinator hook in Claude Code (coordinator role): a coordinator session keeps fleet-coord-watch running ----
if has_role coordinator; then HOOK_ACT=--add; else HOOK_ACT=--remove; fi
if has_role coordinator || [ -f "$CLAUDE_SETTINGS" ]; then
  HOOK_OUT=$(PYTHONPATH="$PKG_DIR" "$PY" -m fleet.claude_hook_setup --settings "$CLAUDE_SETTINGS" --command "$BIN/fleet-coord-hook" $HOOK_ACT) \
    || die "could not update $CLAUDE_SETTINGS for the coordinator hook"
  case "$HOOK_OUT" in
    changed) if has_role coordinator; then did "coordinator hook added to $CLAUDE_SETTINGS"; else did "coordinator hook removed from $CLAUDE_SETTINGS (role not in install.roles)"; fi ;;
    *) has_role coordinator && ok "coordinator hook in $CLAUDE_SETTINGS" ;;
  esac
fi

# ---- the lane guard in Claude Code (lanes role): a lane under lanes.home never opens a dialog nobody would answer ----
if has_role lanes; then GUARD_ACT=--add; else GUARD_ACT=--remove; fi
if has_role lanes || [ -f "$CLAUDE_SETTINGS" ]; then
  GUARD_OUT=$(PYTHONPATH="$PKG_DIR" "$PY" -m fleet.claude_hook_setup --settings "$CLAUDE_SETTINGS" --hook guard \
    --command "$BIN/fleet-lane-guard --home $("$PY" -c 'import shlex,sys; print(shlex.quote(sys.argv[1]))' "$C_LANE_HOME")" $GUARD_ACT) \
    || die "could not update $CLAUDE_SETTINGS for the lane guard"
  case "$GUARD_OUT" in
    changed) if has_role lanes; then did "lane guard added to $CLAUDE_SETTINGS"; else did "lane guard removed from $CLAUDE_SETTINGS (role not in install.roles)"; fi ;;
    *) has_role lanes && ok "lane guard in $CLAUDE_SETTINGS" ;;
  esac
fi

# ---- gh in a lane merges only a pull request whose checks all passed (lanes role) ----
LANE_BIN=$HOME/.local/share/fleet/lane-bin
if has_role lanes; then
  if [ "$(readlink "$LANE_BIN/gh" 2>/dev/null)" = "$BIN/fleet-gh" ]; then ok "lane gh in $LANE_BIN"
  else mkdir -p "$LANE_BIN"; ln -sfn "$BIN/fleet-gh" "$LANE_BIN/gh"; PKG_CHANGED=1; did "lane gh linked in $LANE_BIN (a running lane gets it at its next start)"; fi
elif [ -L "$LANE_BIN/gh" ]; then rm -f "$LANE_BIN/gh"; did "lane gh removed from $LANE_BIN (role not in install.roles)"; fi

# ---- the lane agent command (lanes role) ----
if has_role lanes; then
  if [ "$C_LANE_CMD0" = claude ] && ! command -v claude >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/claude" ]; then
    say "installing Claude Code (official installer)"
    curl -fsSL https://claude.ai/install.sh | bash >/dev/null || die "Claude Code install failed"
    did "Claude Code installed"; true
  fi
  export PATH="$HOME/.local/bin:$PATH"
  command -v "$C_LANE_CMD0" >/dev/null 2>&1 || bad "lanes.command starts with $C_LANE_CMD0, which is not on PATH"
fi

# ---- systemd user services ----
UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
UNIT_PATH=$(lane_env_path "$BIN")

WANT_UNITS=""
has_role lanes && WANT_UNITS="$WANT_UNITS fleet-lane-watch"
has_role map && WANT_UNITS="$WANT_UNITS fleet-ledger-map"
if [ -n "$WANT_UNITS" ]; then
  command -v systemctl >/dev/null 2>&1 || bad "the lanes and map roles run as systemd user services; this machine has no systemd"
  systemctl --user show-environment >/dev/null 2>&1 || bad "no systemd user manager for $(id -un); sign in through a normal login (ssh) or run: sudo loginctl enable-linger $(id -un)"
  sed_esc() { printf '%s' "$1" | sed -e 's/[#&\\]/\\&/g'; }
  case "$BIN$UNIT_PATH$TARGET" in *[[:space:]%\\\"\'\$\`]*) die "systemd units cannot take a path with spaces or %: $TARGET / $BIN / $UNIT_PATH" ;; esac
  mkdir -p "$UNIT_DIR"
  RELOAD=0; CHANGED_UNITS=""
  for u in $WANT_UNITS; do
    tmp=$(mktemp)
    sed -e "s#@BIN@#$(sed_esc "$BIN")#g" -e "s#@PATH@#$(sed_esc "$UNIT_PATH")#g" -e "s#@FLEET_CONFIG@#$(sed_esc "$TARGET")#g" "$PKG_DIR/systemd/$u.service.in" > "$tmp"
    if cmp -s "$tmp" "$UNIT_DIR/$u.service"; then rm -f "$tmp"; ok "unit $u"
    else install -m 644 "$tmp" "$UNIT_DIR/$u.service"; rm -f "$tmp"; RELOAD=1; CHANGED_UNITS="$CHANGED_UNITS $u"; did "unit $u written"; fi
  done
  [ "$RELOAD" = 1 ] && systemctl --user daemon-reload
  CFG_SUM=$(sha256sum "$TARGET" | cut -d' ' -f1)
  CFG_CHANGED=0; [ "$(cat "$STATE/config.sha256" 2>/dev/null)" = "$CFG_SUM" ] || CFG_CHANGED=1
  for u in $WANT_UNITS; do
    if ! systemctl --user is-enabled -q "$u" 2>/dev/null; then systemctl --user enable -q "$u" && did "$u enabled at boot"; fi
    if ! systemctl --user is-active -q "$u"; then systemctl --user start "$u" && did "$u started"
    elif [ -n "${PKG_CHANGED:-}" ] || [ "$CFG_CHANGED" = 1 ] || case " $CHANGED_UNITS " in *" $u "*) true ;; *) false ;; esac; then
      systemctl --user restart "$u" && did "$u restarted to take the new version"
    else ok "$u running"; fi
  done
  [ "$CFG_CHANGED" = 1 ] && printf '%s\n' "$CFG_SUM" > "$STATE/config.sha256"
fi
# the slice that holds every lane's scope, with the limits on all lanes together (applied live on reload)
if has_role lanes; then
  tmp=$(mktemp)
  sed -e "s#@MEMORY_HIGH@#$C_MEM_HIGH_TOTAL#g" -e "s#@MEMORY_MAX@#$C_MEM_MAX_TOTAL#g" "$PKG_DIR/systemd/fleet.slice.in" > "$tmp"
  if cmp -s "$tmp" "$UNIT_DIR/fleet.slice"; then rm -f "$tmp"; ok "fleet.slice (all lanes: high ${C_MEM_HIGH_TOTAL:-none}, max ${C_MEM_MAX_TOTAL:-none})"
  else install -m 644 "$tmp" "$UNIT_DIR/fleet.slice"; rm -f "$tmp"; systemctl --user daemon-reload; did "fleet.slice written (all lanes: high ${C_MEM_HIGH_TOTAL:-none}, max ${C_MEM_MAX_TOTAL:-none})"; fi
  systemctl is-active -q systemd-oomd 2>/dev/null || say "note: systemd-oomd is not running, so nothing ends a lane under sustained memory pressure before the hard limits; install it (sudo apt-get install systemd-oomd)"
elif [ -f "$UNIT_DIR/fleet.slice" ] && grep -q '^# fleet-install' "$UNIT_DIR/fleet.slice"; then
  rm -f "$UNIT_DIR/fleet.slice"; systemctl --user daemon-reload; did "fleet.slice removed (role not in install.roles)"
fi
# a unit from a role this machine no longer has is stopped and removed
for u in fleet-lane-watch fleet-ledger-map; do
  case " $WANT_UNITS " in *" $u "*) continue ;; esac
  if [ -f "$UNIT_DIR/$u.service" ] && grep -q '^# fleet-install' "$UNIT_DIR/$u.service"; then
    systemctl --user disable -q --now "$u" 2>/dev/null || true; rm -f "$UNIT_DIR/$u.service"; systemctl --user daemon-reload
    did "unit $u removed (role not in install.roles)"
  fi
done

# ---- proof: the services stay up; lanes need a signed-in Claude Code ----
if [ -n "$WANT_UNITS" ]; then
  sleep 3
  for u in $WANT_UNITS; do systemctl --user is-active -q "$u" || die "$u is not running; see: journalctl --user -u $u -n 50"; done
  ok "services running:$WANT_UNITS"
fi
NOT_READY=""
if has_role lanes && [ "$(basename "$C_LANE_CMD0")" = claude ]; then
  AUTH=$("$C_LANE_CMD0" auth status --json 2>/dev/null | "$PY" -c 'import json,sys
try: d=json.load(sys.stdin)
except ValueError: d={}
print("in" if d.get("loggedIn") is True else "out", d.get("authMethod", ""))' 2>/dev/null || echo "out")
  case "$AUTH" in
    "in claude.ai") ok "Claude Code signed in (claude.ai)" ;;
    in*) say "note: Claude Code is signed in with ${AUTH#in }, not a claude.ai login; lanes get no claude.ai connectors" ;;
    *) NOT_READY="Claude Code is not signed in: run 'claude' once on this machine and sign in with /login as the account lanes should use, then lanes can start" ;;
  esac
fi
say "done, $CHANGES change(s)"
[ -n "$NOT_READY" ] && { say "not ready: $NOT_READY"; exit 4; }
exit 0
