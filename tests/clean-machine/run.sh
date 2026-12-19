#!/usr/bin/env bash
# Clean-machine install test. Needs docker. Builds a fresh systemd Ubuntu container, runs install.sh as a normal
# user against a GCS emulator and a gcloud stand-in, sends a request through the ledger and checks that a lane picks
# it up, then runs install.sh again and checks that nothing changed. Exit 0 pass, 3 a check failed, 1 the test broke.
#   test/clean-machine/run.sh [PACKAGE_DIR]   (default: the package this file sits in)
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PKG=${1:-$(cd "$HERE/../.." && pwd)}
N=fleet-clean-$$; NET=$N-net; IMG=fleet-clean-machine:test
FAILS=0; PASSES=0
pass() { PASSES=$((PASSES + 1)); echo "PASS $*"; }
fail() { FAILS=$((FAILS + 1)); echo "FAIL $*"; }
cleanup() { docker rm -f "$N" "$N-coord" "$N-gcs" >/dev/null 2>&1; docker network rm "$NET" "$NET-coord" >/dev/null 2>&1; rm -rf "${KEYDIR:-/nonexistent}"; }
trap cleanup EXIT
[ -f "$PKG/install.sh" ] && [ -f "$PKG/pyproject.toml" ] || { echo "no package at $PKG" >&2; exit 1; }

docker build -q -t "$IMG" "$HERE" >/dev/null || exit 1
docker network create "$NET" >/dev/null || exit 1
docker run -d --name "$N-gcs" --network "$NET" --network-alias fake-gcs fsouza/fake-gcs-server:1.52.2 \
  -scheme http -port 4443 -backend memory -public-host fake-gcs:4443 >/dev/null || exit 1
docker run -d --name "$N" --network "$NET" --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
  --tmpfs /run --tmpfs /run/lock "$IMG" >/dev/null || exit 1
for _ in $(seq 60); do docker exec "$N" systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded' && break; sleep 1; done

# as the user, through a real PAM login session (like ssh)
U() { docker exec -i "$N" su - fleet -c "export STORAGE_EMULATOR_HOST=http://fake-gcs:4443 PATH=\$HOME/.local/bin:\$PATH; $1"; }

docker cp "$PKG" "$N:/home/fleet/fleet-pkg" && docker cp "$HERE/stand-in-lane" "$N:/home/fleet/stand-in-lane"
docker exec "$N" chown -R fleet:fleet /home/fleet

CONF='[store]
backend = "gcs"
bucket = "example-fleet-bucket"
credentials = "~/.config/fleet/key.json"
[lanes]
command = "/home/fleet/stand-in-lane"
prompt = "{lane_slug}"
poll_seconds = 2
[map]
credentials = "~/.config/fleet/map-key.json"
[install]
roles = ["coordinator", "lanes", "map"]
manage_cloud = true
project = "example-project"
service_account = "fleet-agent"
map_service_account = "fleet-map"'
U "cat > ~/fleet.toml" <<<"$CONF"
U "grep -v '^bucket' ~/fleet.toml | sed 's/^project = .*/project = \"\"/' > ~/broken.toml"
U "sed -e 's/^bucket = .*/bucket = \"192.168.5.4\"/' -e 's#^command = .*#command = \"claude \x27unbalanced\"#' -e 's/^backend = .*/&\nprefix = \"logs\/\"/' -e 's/^project = .*/&\nlocation = \"not a place\"/' ~/fleet.toml > ~/broken2.toml"
# test only: the services reach the emulator through this drop-in, which the installer must leave alone
U 'for u in fleet-lane-watch fleet-ledger-map; do mkdir -p ~/.config/systemd/user/$u.service.d; printf "[Service]\nEnvironment=STORAGE_EMULATOR_HOST=http://fake-gcs:4443\n" > ~/.config/systemd/user/$u.service.d/emulator.conf; done'

echo "== 1. a missing value fails clearly and changes nothing"
OUT=$(U "~/fleet-pkg/install.sh --config ~/broken.toml" 2>&1); RC=$?
echo "$OUT" | sed 's/^/   | /'
[ $RC = 2 ] && pass "exit 2 on a bad config" || fail "exit $RC on a bad config (want 2)"
echo "$OUT" | grep -q 'store.bucket' && pass "names store.bucket" || fail "store.bucket not named"
echo "$OUT" | grep -q 'install.project is not set' && pass "names install.project" || fail "install.project not named"
U "cat > ~/broken3.toml" <<'B3'
[store]
bucket = "example-google-bucket"
credentials = "/nonexistent/key.json"
[lanes]
bogus = 1
[map]
credentials = "/nonexistent/map.json"
[install]
roles = [1, "lanes"]
manage_cloud = "false"
retention_days = true
B3
OUT=$(U "FLEET_BUCKET=sneaky ~/fleet-pkg/install.sh --config ~/broken3.toml" 2>&1); RC=$?
echo "$OUT" | sed 's/^/   | /'
[ $RC = 2 ] && pass "exit 2 on a third bad config" || fail "exit $RC on the third bad config"
for w in "unknown key lanes.bogus" "unknown role 1" "manage_cloud must be true or false" "retention_days must be a whole number" "example-google-bucket" "store.credentials points at" "map.credentials points at"; do echo "$OUT" | grep -qF "$w" && pass "names: $w" || fail "not named: $w"; done
echo "$OUT" | grep -q Traceback && fail "python traceback shown" || pass "no traceback"
U "cat > ~/broken4.toml" <<'B4'
[store]
bucket = "example-fleet-bucket"
prefix = 7
credentials = "~/k.json"
[map]
bind = "0.0.0.0"
credentials = "~/k.json"
[install]
roles = ["map"]
manage_cloud = true
project = "example-project"
map_service_account = "fleet-map"
service_account = "fleet-map"
location = "fake-region"
B4
OUT=$(U "~/fleet-pkg/install.sh --config ~/broken4.toml" 2>&1); RC=$?
echo "$OUT" | sed 's/^/   | /'
[ $RC = 2 ] && pass "exit 2 on a fourth bad config" || fail "exit $RC on the fourth bad config"
for w in "store.prefix must be a quoted string" "map.bind '0.0.0.0' is not loopback" "the same file" "must differ from install.service_account"; do echo "$OUT" | grep -qF "$w" && pass "names: $w" || fail "not named: $w"; done
echo "$OUT" | grep -q Traceback && fail "python traceback shown" || pass "no traceback"
OUT=$(U "~/fleet-pkg/install.sh --config ~/broken2.toml" 2>&1); RC=$?
echo "$OUT" | sed 's/^/   | /'
[ $RC = 2 ] && pass "exit 2 on a second bad config" || fail "exit $RC on the second bad config (want 2)"
for w in "store.bucket '192.168.5.4' has a dot" "install.location" "store.prefix" "lanes.command has unbalanced quotes"; do echo "$OUT" | grep -qF "$w" && pass "names: $w" || fail "not named: $w"; done
docker exec "$N" bash -c 'mkdir -p /opt/nopy && for f in /usr/bin/*; do case "$f" in *python*) ;; *) ln -sf "$f" /opt/nopy/ ;; esac; done'
OUT=$(docker exec -i "$N" su - fleet -c "PATH=/opt/nopy ~/fleet-pkg/install.sh --config ~/broken.toml" 2>&1); RC=$?
echo "$OUT" | sed 's/^/   | nopython: /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "install.project is not set" && pass "without python: bad config named, exit 2" || fail "without python: exit $RC"
U "test ! -e ~/.local/share/uv && ls /tmp | grep -c '^tmp' | grep -qx 0" && pass "without python: no uv or python left behind" || fail "without python: files left behind"
U "test ! -e ~/.config/fleet/fleet.toml && test ! -e ~/.local/bin/uv && test ! -s /var/lib/gstub/calls.log" && pass "nothing installed or called" || fail "a bad config changed something"

echo "== 2. first install"
OUT=$(U "cd ~/fleet-pkg && make install CONFIG=\$HOME/fleet.toml" 2>&1); RC=$?
echo "$OUT" | sed 's/^/   | /'
[ $RC = 0 ] && pass "make install exit 0" || fail "make install exit $RC"
for w in "bucket gs://example-fleet-bucket created" "retention rule set" "service account fleet-agent@" "key for fleet-agent written" "fleet-map@example-project.iam.gserviceaccount.com given roles/storage.objectViewer" "tmux installed" "fleet tools installed" "coordinator hook added to" "linger on" "fleet-lane-watch started" "fleet-ledger-map started" "services running"; do
  echo "$OUT" | grep -qF "$w" && pass "first run: $w" || fail "first run missing: $w"
done
U "stat -c '%a' ~/.config/fleet/key.json ~/.config/fleet/map-key.json ~/.config/fleet/fleet.toml | sort -u" | grep -qx 600 && pass "keys and config are mode 600" || fail "key or config mode is not 600"

GS=$(U "cat /var/lib/gstub/state.json")
echo "$GS" | python3 -c '
import json,sys; s=json.load(sys.stdin); b=s["buckets"]["example-fleet-bucket"]
assert b["lifecycle"]=={"rule":[{"action":{"type":"Delete"},"condition":{"age":1,"matchesPrefix":["logs/","meta/"]}}]}, b.get("lifecycle")
iam={x["role"]:x["members"] for x in b["iam"]}
assert iam=={"roles/storage.objectAdmin":["serviceAccount:fleet-agent@example-project.iam.gserviceaccount.com"],"roles/storage.objectViewer":["serviceAccount:fleet-map@example-project.iam.gserviceaccount.com"]}, iam
assert sorted(s["accounts"])==["fleet-agent@example-project.iam.gserviceaccount.com","fleet-map@example-project.iam.gserviceaccount.com"] and s["keys"]==2
' && pass "cloud state: one retention rule, two accounts, two roles, two keys" || fail "cloud state is not as configured"
U "curl -fsS http://fake-gcs:4443/storage/v1/b/example-fleet-bucket" | grep -q '"name": *"example-fleet-bucket"' && pass "bucket exists in the storage service" || fail "bucket missing from the storage service"
U "python3 -c 'import json,os; print(json.load(open(os.path.expanduser(\"~/.config/fleet/key.json\")))[\"client_email\"])'" | grep -qx 'fleet-agent@example-project.iam.gserviceaccount.com' && pass "key belongs to fleet-agent" || fail "key account wrong"

HOOKCMD=$(U "python3 -c 'import json,os; s=json.load(open(os.path.expanduser(\"~/.claude/settings.json\"))); print(s[\"hooks\"][\"UserPromptSubmit\"][-1][\"hooks\"][0][\"command\"])'")
case "$HOOKCMD" in */fleet-coord-hook) pass "coordinator hook registered in Claude Code settings" ;; *) fail "coordinator hook not registered ($HOOKCMD)" ;; esac
U "echo '{\"session_id\":\"clean-1\",\"hook_event_name\":\"UserPromptSubmit\"}' | $HOOKCMD" | grep -q . && fail "unmarked session told to watch" || pass "unmarked session gets nothing from the hook"
U "echo '{\"session_id\":\"clean-1\",\"hook_event_name\":\"UserPromptSubmit\"}' | $HOOKCMD --mark; echo '{\"session_id\":\"clean-1\",\"hook_event_name\":\"UserPromptSubmit\"}' | $HOOKCMD" | grep -q 'fleet-coord-watch.*Monitor' && pass "coordinator session told to keep fleet-coord-watch under Monitor" || fail "coordinator session not told"

GUARDCMD=$(U "python3 -c 'import json,os; s=json.load(open(os.path.expanduser(\"~/.claude/settings.json\"))); g=[g for g in s[\"hooks\"][\"PreToolUse\"] if \"fleet-lane-guard\" in g[\"hooks\"][0][\"command\"]][0]; print(g[\"matcher\"]); print(g[\"hooks\"][0][\"command\"])'")
case "$GUARDCMD" in AskUserQuestion*/fleet-lane-guard*) pass "lane guard registered on PreToolUse in Claude Code settings" ;; *) fail "lane guard not registered ($GUARDCMD)" ;; esac
GUARDCMD=$(printf '%s\n' "$GUARDCMD" | tail -1)
U "echo '{\"cwd\":\"/home/fleet/lanes/x\",\"tool_name\":\"AskUserQuestion\"}' | $GUARDCMD" >/dev/null 2>&1; [ $? = 2 ] && pass "lane guard refuses a dialog in a lane" || fail "lane guard let a lane open a dialog"
U "echo '{\"cwd\":\"/tmp\",\"tool_name\":\"AskUserQuestion\"}' | $GUARDCMD" >/dev/null 2>&1 && pass "lane guard passes a session outside the lanes" || fail "lane guard blocked a session outside the lanes"

OUT=$(U "cd ~/fleet-pkg && make install CONFIG=\$HOME/no-such.toml" 2>&1); RC=$?
[ $RC = 2 ] && echo "$OUT" | grep -qF "no config at /home/fleet/no-such.toml" && pass "make install names a missing config (exit 2)" || fail "make install with a missing config: exit $RC"

echo "== 3. a test request reaches a lane"
U "fleet-ledger request demo --name 'Demo request' --words 'clean machine test' && fleet-ledger place demo-lane --name 'Demo lane' --request demo --item 'first|the lane answered'" || fail "could not write the request"
GOT=""
for _ in $(seq 60); do
  J=$(U "fleet-ledger lane demo-lane" 2>/dev/null)
  echo "$J" | grep -q '"verdict": "reached by lane demo-lane"' && { GOT=1; break; }; sleep 2
done
echo "$J" | sed 's/^/   | /'
[ -n "$GOT" ] && pass "lane answered in the ledger" || fail "no answer from the lane in 120 s"
for _ in $(seq 15); do echo "$J" | grep -q '"state": "running"' && break; sleep 2; J=$(U "fleet-ledger lane demo-lane" 2>/dev/null); done
echo "$J" | grep -q '"state": "running"' && pass "lane state running" || fail "lane state not running"
U "tmux has-session -t =lane-demo-lane" && pass "tmux session lane-demo-lane alive" || fail "no tmux session for the lane"
U "curl -fsS http://127.0.0.1:4310/" | grep -q 'Demo lane' && pass "lane map shows the lane" || fail "lane map does not show the lane"
U "curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:4310/" | grep -qx 405 && pass "lane map refuses writes (405)" || fail "lane map accepted a POST"
U "fleet-ledger show" | grep -q '^lane demo-lane | Demo lane | running' && pass "fleet-ledger show lists the running lane" || fail "fleet-ledger show does not list the lane"
U "fleet-ledger send demo-lane 'Add a second line that says goodbye'" || fail "fleet-ledger send failed"
GOT=""; for _ in $(seq 45); do U "grep -q goodbye ~/received-demo-lane.txt" 2>/dev/null && { GOT=1; break; }; sleep 2; done
[ -n "$GOT" ] && pass "fleet-ledger send typed the message into the lane" || fail "message never reached the lane"
U "fleet-ledger place demo-lane --name 'Demo lane' --request demo --item 'second|a new item'" || fail "place of a new item failed"
GOT=""; for _ in $(seq 45); do U "grep -q 'New items in your ledger record.*second' ~/received-demo-lane.txt" 2>/dev/null && { GOT=1; break; }; sleep 2; done
[ -n "$GOT" ] && pass "a new item reached the running lane" || fail "the new item never reached the lane"
U "cp ~/fleet-pkg/fleet.example.toml ~/from-example.toml && sed -i 's/^bucket = \"\"/bucket = \"example-fleet-bucket\"/; s#^credentials = \"\" *\(\# service\)#credentials = \"~/.config/fleet/key.json\" \1#' ~/from-example.toml"
OUT=$(U "cd ~/fleet-pkg && make install-check CONFIG=\$HOME/from-example.toml" 2>&1); RC=$?
[ $RC = 0 ] && pass "the shipped example passes --check once bucket and key are set" || { fail "the shipped example fails --check (exit $RC)"; echo "$OUT" | sed 's/^/   | /'; }

echo "== 4. second install changes nothing"
BEFORE=$(U 'wc -l < /var/lib/gstub/calls.log; tmux list-panes -t =lane-demo-lane -F "#{pane_pid}"; grep -c MUTATE /var/lib/gstub/calls.log; md5sum ~/.config/fleet/* ~/.config/systemd/user/*.service | sort; stat -c "%n %Y" ~/.config/systemd/user/*.service ~/.local/state/fleet/*; systemctl --user show -p MainPID --value fleet-lane-watch fleet-ledger-map; ls -l --time-style=+%s ~/.local/share/uv/tools/fleet/bin | md5sum')
MUT1=$(U "grep -c MUTATE /var/lib/gstub/calls.log")
OUT=$(U "~/fleet-pkg/install.sh --config ~/fleet.toml" 2>&1); RC=$?
echo "$OUT" | sed 's/^/   | /'
[ $RC = 0 ] && pass "second run exit 0" || fail "second run exit $RC"
echo "$OUT" | grep -qx 'fleet-install: done, 0 change(s)' && pass "second run reports 0 changes" || fail "second run reported changes"
echo "$OUT" | grep -q 'changed:' && fail "second run printed a change line" || pass "no change lines"
MUT2=$(U "grep -c MUTATE /var/lib/gstub/calls.log")
[ "$MUT1" = "$MUT2" ] && pass "no changing cloud call ($MUT2 total, all from the first run)" || fail "second run made $((MUT2 - MUT1)) changing cloud call(s)"
AFTER=$(U 'wc -l < /var/lib/gstub/calls.log; tmux list-panes -t =lane-demo-lane -F "#{pane_pid}"; grep -c MUTATE /var/lib/gstub/calls.log; md5sum ~/.config/fleet/* ~/.config/systemd/user/*.service | sort; stat -c "%n %Y" ~/.config/systemd/user/*.service ~/.local/state/fleet/*; systemctl --user show -p MainPID --value fleet-lane-watch fleet-ledger-map; ls -l --time-style=+%s ~/.local/share/uv/tools/fleet/bin | md5sum')
# the call count line grows (reads); everything else must match
[ "$(echo "$BEFORE" | sed 1d)" = "$(echo "$AFTER" | sed 1d)" ] && pass "files, keys, units, state, tool install, service PIDs and the lane process unchanged" || { fail "something changed on the second run"; diff <(echo "$BEFORE") <(echo "$AFTER"); }
LS=$(U "ls -A ~/.config/fleet/"); echo "$LS" | sed 's/^/   | ls: /'
echo "$LS" | grep -q bak && fail "second run backed up the config" || pass "no config backup made"
U "test -s ~/.config/systemd/user/fleet-lane-watch.service.d/emulator.conf" && pass "admin drop-in left alone" || fail "drop-in removed"

echo "== 5. restarting the watcher keeps the lane; reboot brings services back"
T0=$(U "date '+%Y-%m-%d %H:%M:%S'")
U "systemctl --user restart fleet-lane-watch; sleep 4; tmux has-session -t =lane-demo-lane" && pass "lane survives a watcher restart" || fail "watcher restart ended the lane"
JR=$(U "sleep 6; journalctl --user -u fleet-lane-watch --since '$T0' --no-pager -o cat"); echo "$JR" | sed 's/^/   | journal: /'
echo "$JR" | grep -q 'started lane-demo-lane' && fail "restarted watcher started the lane again" || pass "no duplicate lane start after restart"
docker restart "$N" >/dev/null
for _ in $(seq 60); do docker exec "$N" systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded' && break; sleep 1; done
sleep 5
docker exec "$N" bash -c 'systemctl --user -M fleet@ is-active fleet-lane-watch fleet-ledger-map' 2>/dev/null | grep -c '^active' | grep -qx 2 \
  && pass "both services up after reboot without a login (linger)" || fail "services not up after reboot"

echo "== 6. --check validates without changing anything"
U "~/fleet-pkg/install.sh --check" | sed 's/^/   | /'
SNAP='find ~ /var/lib/gstub -xdev \( -path "*/.cache" -o -path "*/proc" \) -prune -o -type f -newer /tmp/check-mark -print 2>/dev/null | grep -v -e "/.local/state/fleet/lane-watch" -e "/lanes/" -e "/.claude.json" -e "/var/lib/gstub/calls.log" | sort'
U "touch /tmp/check-mark; sleep 1"; M0=$(U "grep -c MUTATE /var/lib/gstub/calls.log")
U "~/fleet-pkg/install.sh --check >/dev/null" && pass "--check passes on the installed config" || fail "--check failed"
U "~/fleet-pkg/install.sh --check --config ~/broken3.toml >/dev/null 2>&1"; [ $? = 2 ] && pass "--check exits 2 on a bad config" || fail "--check did not exit 2 on a bad config"
[ "$(U "grep -c MUTATE /var/lib/gstub/calls.log")" = "$M0" ] && pass "--check made no changing cloud call" || fail "--check made a changing cloud call"
CH=$(U "$SNAP"); [ -z "$CH" ] && pass "--check wrote no file" || { fail "--check wrote files"; echo "$CH" | sed 's/^/   | /'; }

echo "== 7. a key left readable by others is repaired, then the next run is clean again"
U "chmod 644 ~/.config/fleet/key.json ~/.config/fleet/fleet.toml"
OUT=$(U "~/fleet-pkg/install.sh" 2>&1); echo "$OUT" | grep -F 'changed:' | sed 's/^/   | /'
echo "$OUT" | grep -qF "key.json made readable by its owner only" && echo "$OUT" | grep -qF "fleet.toml made readable by its owner only" && U "stat -c %a ~/.config/fleet/key.json ~/.config/fleet/fleet.toml | sort -u" | grep -qx 600 && pass "key and config modes repaired to 600" || fail "key or config mode not repaired"
U "~/fleet-pkg/install.sh" 2>&1 | grep -qx 'fleet-install: done, 0 change(s)' && pass "next run 0 changes" || fail "run after repair still changes"

echo "== 8. retention rules: a rule on the ledger stops the install; old rules on logs/ meta/ are replaced, others kept"
seed() { docker exec -i "$N" python3 -c "import json,sys; p='/var/lib/gstub/state.json'; s=json.load(open(p)); s['buckets']['example-fleet-bucket']['lifecycle']={'rule': json.loads(sys.argv[1])}; json.dump(s,open(p,'w'))" "$1"; }
seed '[{"action":{"type":"Delete"},"condition":{"age":1,"matchesPrefix":["logs/","ledger/"]}}]'
OUT=$(U "~/fleet-pkg/install.sh" 2>&1); RC=$?; echo "$OUT" | tail -2 | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "deletes objects under the ledger prefix ledger/" && pass "ledger-deleting rule stops the install in preflight" || fail "ledger-deleting rule not caught (exit $RC)"
U "cp ~/fleet.toml ~/changed.toml; echo '# a comment' >> ~/changed.toml"; C0=$(U "md5sum ~/.config/fleet/fleet.toml; ls -A ~/.config/fleet")
OUT=$(U "~/fleet-pkg/install.sh --config ~/changed.toml" 2>&1); RC=$?
[ $RC = 2 ] && [ "$(U "md5sum ~/.config/fleet/fleet.toml; ls -A ~/.config/fleet")" = "$C0" ] && pass "a changed config is not installed when the rule check refuses" || fail "config changed despite the refusal (exit $RC)"
seed '[{"action":{"type":"Delete"},"condition":{"age":30}}]'
OUT=$(U "~/fleet-pkg/install.sh" 2>&1); RC=$?
[ $RC = 2 ] && echo "$OUT" | grep -qF "deletes objects under the ledger prefix" && pass "bucket-wide delete rule stops the install" || fail "bucket-wide delete rule not caught (exit $RC)"
seed '[{"action":{"type":"Delete"},"condition":{"age":7,"matchesPrefix":["logs/","archives/"]}},{"action":{"type":"SetStorageClass","storageClass":"COLDLINE"},"condition":{"age":90}},{"action":{"type":"Delete"},"condition":{"numNewerVersions":3}}]'
OUT=$(U "~/fleet-pkg/install.sh" 2>&1); echo "$OUT" | grep -F 'changed:' | sed 's/^/   | /'
docker exec "$N" python3 -c "
import json; r=json.load(open('/var/lib/gstub/state.json'))['buckets']['example-fleet-bucket']['lifecycle']['rule']
assert r==[{'action':{'type':'Delete'},'condition':{'age':7,'matchesPrefix':['archives/']}},{'action':{'type':'SetStorageClass','storageClass':'COLDLINE'},'condition':{'age':90}},{'action':{'type':'Delete'},'condition':{'numNewerVersions':3}},{'action':{'type':'Delete'},'condition':{'age':1,'matchesPrefix':['logs/','meta/']}}], r" \
  && pass "logs/ dropped from the mixed rule, archives/ and unrelated rules kept" || fail "rules not merged as expected"
U "~/fleet-pkg/install.sh" 2>&1 | grep -qx 'fleet-install: done, 0 change(s)' && pass "next run 0 changes" || fail "run after rule merge still changes"

echo "== 9. a bucket that belongs to another project is refused"
docker exec "$N" python3 -c "import json; p='/var/lib/gstub/state.json'; s=json.load(open(p)); s['buckets']['foreign-bucket']={'iam':[],'project_number':'999'}; json.dump(s,open(p,'w'))"
U "sed 's/^bucket = .*/bucket = \"foreign-bucket\"/' ~/fleet.toml > ~/foreign.toml"
M0=$(U "grep -c MUTATE /var/lib/gstub/calls.log"); C0=$(U "md5sum ~/.config/fleet/fleet.toml; ls ~/.config/fleet")
OUT=$(U "~/fleet-pkg/install.sh --config ~/foreign.toml" 2>&1); RC=$?; echo "$OUT" | grep error | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "belongs to project number 999" && pass "foreign bucket refused in preflight" || fail "foreign bucket not refused (exit $RC)"
[ "$(U "grep -c MUTATE /var/lib/gstub/calls.log")" = "$M0" ] && pass "no cloud change on the foreign bucket" || fail "cloud changed for a foreign bucket"
[ "$(U "md5sum ~/.config/fleet/fleet.toml; ls ~/.config/fleet")" = "$C0" ] && pass "installed config untouched" || fail "installed config changed by a refused install"

echo "== 10. more refusals before any change: wrong-account key, relative path, map without a read-only account, spaced config path"
U "python3 -c 'import json; json.dump({\"type\": \"service_account\", \"private_key_id\": \"x\", \"private_key\": \"-----BEGIN PRIVATE KEY-----\", \"client_email\": \"someone@example-other.iam.gserviceaccount.com\"}, open(\"/home/fleet/wrong.json\", \"w\")); json.dump({\"client_email\": \"fleet-agent@example-project.iam.gserviceaccount.com\"}, open(\"/home/fleet/partial.json\", \"w\"))'"
U "sed 's#^credentials = \"~/.config/fleet/key.json\"#credentials = \"/home/fleet/wrong.json\"#' ~/fleet.toml > ~/wrongkey.toml"
U "sed -e 's#^credentials = \"~/.config/fleet/key.json\"#credentials = \"keys/k.json\"#' -e '/^map_service_account/d' ~/fleet.toml > ~/relative.toml"
M0=$(U "grep -c MUTATE /var/lib/gstub/calls.log"); C0=$(U "md5sum ~/.config/fleet/fleet.toml; ls -A ~/.config/fleet ~/.local/share/uv/tools")
OUT=$(U "~/fleet-pkg/install.sh --config ~/wrongkey.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "holds a key for 'someone@example-other" && pass "wrong-account key refused" || fail "wrong-account key not refused (exit $RC)"
U "sed 's#^credentials = \"~/.config/fleet/key.json\"#credentials = \"/home/fleet/partial.json\"#' ~/fleet.toml > ~/partial.toml"
OUT=$(U "~/fleet-pkg/install.sh --config ~/partial.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "is not a complete service-account key" && pass "incomplete key refused" || fail "incomplete key not refused (exit $RC)"
U "mkdir -p '/home/fleet/odd dir' && cp ~/stand-in-lane '/home/fleet/odd dir/odd-lane'"
U "cat > ~/local-bad.toml" <<'B6'
[store]
backend = "local"
path = """/home/fleet/a
b"""
[lanes]
command = "'/home/fleet/odd dir/odd-lane'"
[install]
roles = ["lanes"]
B6
U "printf '[store]\nbackend = \"local\"\npath = \"/root/fleet\"\n[install]\nroles = [\"coordinator\"]\n' > ~/local-root.toml"
OUT=$(U "~/fleet-pkg/install.sh --config ~/local-bad.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "store.path contains a line break" && echo "$OUT" | grep -qF "lives in a folder with a space" && pass "line break and spaced lane folder refused" || fail "line break or spaced folder not refused (exit $RC)"
OUT=$(U "~/fleet-pkg/install.sh --config ~/local-root.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "store.path /root/fleet is not writable" && pass "unwritable local store refused" || fail "unwritable local store not refused (exit $RC)"
U "sed -e 's/^poll_seconds = .*/poll_seconds = \"fast\"/' -e 's#^credentials = \"~/.config/fleet/map-key.json\"#credentials = \"/root/map-key.json\"#' ~/fleet.toml > ~/types.toml"
OUT=$(U "~/fleet-pkg/install.sh --config ~/types.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "lanes.poll_seconds must be a number" && echo "$OUT" | grep -qF "the key /root/map-key.json cannot be written" && pass "string number and unwritable key folder refused" || fail "type or key folder not refused (exit $RC)"
OUT=$(U "FLEET_CONFIG='/home/fleet/a\\b.toml' ~/fleet-pkg/install.sh --config ~/fleet.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "backslash" && pass "backslash in the config path refused" || fail "backslash path not refused (exit $RC)"
OUT=$(U "~/fleet-pkg/install.sh --config ~/relative.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "must be an absolute path" && echo "$OUT" | grep -qF "needs install.map_service_account" && pass "relative path and missing map account refused" || fail "relative path or map account not refused (exit $RC)"
OUT=$(U "FLEET_CONFIG='/home/fleet/my dir/fleet.toml' ~/fleet-pkg/install.sh --config ~/fleet.toml" 2>&1); RC=$?; echo "$OUT" | grep '  - ' | sed 's/^/   | /'
[ $RC = 2 ] && echo "$OUT" | grep -qF "the config path /home/fleet/my dir/fleet.toml has a space" && pass "spaced config path refused" || fail "spaced config path not refused (exit $RC)"
[ "$(U "grep -c MUTATE /var/lib/gstub/calls.log")" = "$M0" ] && pass "no cloud change from the refusals" || fail "a refusal changed the cloud"
[ "$(U "md5sum ~/.config/fleet/fleet.toml; ls -A ~/.config/fleet ~/.local/share/uv/tools")" = "$C0" ] && pass "no file change from the refusals" || fail "a refusal changed files"
U "~/fleet-pkg/install.sh" 2>&1 | grep -qx 'fleet-install: done, 0 change(s)' && pass "installed fleet still clean after the refusals" || fail "refusals left the install dirty"

echo "== 11. a location Google refuses fails at the first change, leaving everything else as it was"
U "sed -e 's/^bucket = .*/bucket = \"example-fleet-bucket-two\"/' -e 's/^project = .*/&\nlocation = \"us-mars1\"/' ~/fleet.toml > ~/mars.toml"
M0=$(U "grep -c MUTATE /var/lib/gstub/calls.log"); C0=$(U "md5sum ~/.config/fleet/fleet.toml; ls -A ~/.config/fleet ~/.local/share/uv/tools")
OUT=$(U "~/fleet-pkg/install.sh --config ~/mars.toml" 2>&1); RC=$?; echo "$OUT" | tail -1 | sed 's/^/   | /'
[ $RC = 1 ] && echo "$OUT" | grep -qF "could not create gs://example-fleet-bucket-two" && pass "refused location stops the install" || fail "refused location: exit $RC"
[ "$(U "grep -c MUTATE /var/lib/gstub/calls.log")" = "$M0" ] && [ "$(U "md5sum ~/.config/fleet/fleet.toml; ls -A ~/.config/fleet ~/.local/share/uv/tools")" = "$C0" ] && pass "nothing changed before the refusal" || fail "something changed before the refused location"

echo "== 12. two machines: a coordinator machine and the lane VM meet only through the bucket"
# the coordinator container is on its own network, which reaches the bucket but not the lane VM
docker network create "$NET-coord" >/dev/null && docker network connect --alias fake-gcs "$NET-coord" "$N-gcs" || fail "could not make the coordinator network"
docker run -d --name "$N-coord" --network "$NET-coord" --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
  --tmpfs /run --tmpfs /run/lock "$IMG" >/dev/null || fail "could not start the coordinator machine"
for _ in $(seq 60); do docker exec "$N-coord" systemctl is-system-running 2>/dev/null | grep -qE 'running|degraded' && break; sleep 1; done
C() { docker exec -i "$N-coord" su - fleet -c "export STORAGE_EMULATOR_HOST=http://fake-gcs:4443 PATH=\$HOME/.local/bin:\$PATH; $1"; }
docker exec "$N-coord" getent hosts "$N" >/dev/null 2>&1 && fail "the coordinator machine can reach the lane VM" || pass "the coordinator machine cannot even look up the lane VM (separate network)"
# the key travels once, from the operator, never over a link between the machines
KEYDIR=$(mktemp -d); docker cp "$N:/home/fleet/.config/fleet/key.json" "$KEYDIR/key.json" >/dev/null
docker exec "$N-coord" mkdir -p /home/fleet/.config/fleet && docker cp "$KEYDIR/key.json" "$N-coord:/home/fleet/.config/fleet/key.json" >/dev/null; rm -rf "$KEYDIR"
docker cp "$PKG" "$N-coord:/home/fleet/fleet-pkg" && docker exec "$N-coord" chown -R fleet:fleet /home/fleet && docker exec "$N-coord" chmod 600 /home/fleet/.config/fleet/key.json
C "cat > ~/coord.toml" <<'COORD'
[store]
backend = "gcs"
bucket = "example-fleet-bucket"
credentials = "~/.config/fleet/key.json"
[install]
roles = ["coordinator"]
manage_cloud = false
COORD
OUT=$(C "cd ~/fleet-pkg && make install CONFIG=\$HOME/coord.toml" 2>&1); RC=$?; echo "$OUT" | tail -3 | sed 's/^/   | /'
[ $RC = 0 ] && pass "coordinator machine installs with roles = [coordinator] and the same bucket" || fail "coordinator machine install exit $RC"
C "fleet-ledger request two --name 'Two machines' --words 'placed on the coordinator machine' && fleet-ledger place two-lane --name 'Two-machine lane' --request two --item 'first|the lane VM answered'" || fail "coordinator could not place the request"
GOT=""; for _ in $(seq 60); do C "fleet-ledger lane two-lane" 2>/dev/null | grep -q '"verdict": "reached by lane two-lane"' && { GOT=1; break; }; sleep 2; done
[ -n "$GOT" ] && pass "a request placed on the coordinator machine was answered by a lane on the lane VM" || fail "the lane VM never answered the coordinator machine"
U "tmux has-session -t =lane-two-lane" && pass "the lane runs in tmux on the lane VM (ssh vm -t tmux attach -t lane-two-lane to watch it)" || fail "no lane session on the lane VM"
C "! systemctl --user is-active -q fleet-lane-watch" && pass "the coordinator machine runs no lane watcher" || fail "a lane watcher runs on the coordinator machine"

echo "RESULT $PASSES passed, $FAILS failed"
[ $FAILS = 0 ] || exit 3
