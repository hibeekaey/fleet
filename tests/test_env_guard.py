"""A lane never prints environment or secret values: the guard refuses a command whose dump reaches the session, and
fleet-env-names shows the names only."""

import json
import os
import subprocess
import sys

import pytest
from conftest import SRC

from fleet.env_guard import refusals

# The two commands that printed a live secret into lane sessions on 22-23 Dec 2026, with only project, service, host
# and folder names changed. 1: an App Hosting build read with curl, its config.env dropped by a filter that missed
# config.effectiveEnv. 2: Cloud Run services dumped as JSON, env filtered by jq on name patterns that a secret's name
# also matched.
APPHOSTING_BUILD = """cd ~/lanes/sec/oldbuilds && b=$(head -1 web-del.ids); t=$(timeout 60 gcloud auth \
print-access-token --quiet </dev/null 2>/dev/null); timeout 60 curl -s -H "Authorization: Bearer $t" \
"https://firebaseapphosting.googleapis.com/v1beta/$b" </dev/null | python3 -I -c '
import json,sys; d=json.load(sys.stdin); d.get("config",{}).pop("env",None)
for k in ("source",): d.pop(k,None)
print(json.dumps(d,indent=1)[:1500])'; timeout 60 curl -s -H "Authorization: Bearer $t" \
"https://firebaseapphosting.googleapis.com/v1beta/projects/web-staging/locations/us-central1/backends/web/traffic" \
</dev/null | python3 -I -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({k:v for k,v in d.items() if k \
in ("current","target","rolloutPolicy","reconciling")})[:800])'"""

RUN_SERVICE = """cd /home/me/lanes/ring; git -C wt fetch -q origin; git -C wt checkout -q --detach \
27b83b716604829fe6d44281a1599442e905f932; cd wt; grep -n "func (s \\*Service) resolveCallbackBase" -B6 -A34 \
internal/storefront/service.go; grep -rn "callback" --include=*.go internal/config internal/storefront/*.go | grep -v \
_test | cut -c1-170 | head -30
for x in shop-a-staging:staging-api.shop-a.example shop-b-staging:staging-api.shop-b.example; do echo "== ${x%%:*}"; \
timeout 60 gcloud run services describe api --project ${x%%:*} --region us-central1 --format=json --quiet | jq -r \
'.spec.template.spec.containers[0].env[]|select(.name|test("STOREFRONT|CALLBACK|FRONTEND_URL"))|.name+"="+(.value//"secret ref")'; done
echo "== prod"; for p in shop-a shop-b; do timeout 60 gcloud run services describe api --project $p --region \
us-central1 --format=json --quiet | jq -r '.spec.template.spec.containers[0].env[]|select(.name|test("STOREFRONT|CALLBACK"))\
|.name+"="+(.value//"secret ref")'; done
ls -d ../web-b/src/app/*/ ; find ../web-b/src/app ../web-a/src/app -path '*callback*' ; grep -rn "callback" ../web-b/src \
--include=*.ts --include=*.tsx -il | head
echo "== instalment mail"; cat internal/instalments/mail.go; grep -rn "InstalmentPlan\\w*" internal/events/events.go | head; \
grep -rnE "Publish\\(.*Instal" internal --include=*.go | grep -v _test | cut -c1-200"""


def guard(home, cwd, command, tool="Bash"):
    event = {"cwd": str(cwd), "tool_name": tool, "tool_input": {"command": command}}
    return subprocess.run(
        [sys.executable, "-m", "fleet.lane_guard", "--home", str(home)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONPATH=SRC),
    )


def names(stdin):
    r = subprocess.run(
        [sys.executable, "-m", "fleet.env_names"],
        input=stdin,
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONPATH=SRC),
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.parametrize("command", [APPHOSTING_BUILD, RUN_SERVICE], ids=["apphosting-build", "run-service"])
def test_the_two_commands_that_printed_a_secret_are_refused_and_pass_through_the_helper(tmp_path, command):
    home = tmp_path / "lanes"
    lane = home / "a" / "sub"
    lane.mkdir(parents=True)
    for tool in ("Bash", "Monitor"):
        r = guard(home, lane, command, tool)
        assert r.returncode == 2, r.stderr
        assert "would print environment or secret values" in r.stderr and "fleet-env-names" in r.stderr
    fixed = command.replace("| python3 -I -c '\nimport", "| fleet-env-names; : '\nimport", 1)
    fixed = fixed.replace("--quiet | jq -r", "--quiet | fleet-env-names; : ")
    assert fixed != command
    r = guard(home, lane, fixed)
    assert r.returncode == 0, r.stderr
    assert guard(home, tmp_path, command).returncode == 0, "a session outside the lanes is not checked"


BUILD = {
    "name": "projects/p/locations/l/backends/web/builds/build-1",
    "state": "READY",
    "config": {
        "env": [{"variable": "API_URL", "value": "https://fake.example/VALUE-1"}],
        "effectiveEnv": [
            {"variable": "API_URL", "value": "https://fake.example/VALUE-1"},
            {"variable": "BREVO_API_KEY", "value": "xkeysib-FAKE-VALUE-2"},
            {"variable": "PAYMENT_KEY", "secret": "projects/p/secrets/payment-key"},
        ],
    },
}
SERVICE = {
    "metadata": {"name": "api"},
    "spec": {
        "template": {
            "spec": {
                "containers": [
                    {
                        "image": "img",
                        "env": [
                            {"name": "USSD_CALLBACK_SECRET", "value": "FAKE-VALUE-3"},
                            {"name": "JWT_SECRET", "valueFrom": {"secretKeyRef": {"name": "jwt", "key": "latest"}}},
                        ],
                    }
                ]
            }
        }
    },
}


def test_the_helper_prints_names_never_values():
    out = names(json.dumps(BUILD))
    for n in ("API_URL", "BREVO_API_KEY", "PAYMENT_KEY", "config.effectiveEnv", "(secret ref)"):
        assert n in out
    out += names(json.dumps([SERVICE, dict(SERVICE, metadata={"name": "web"})]))
    assert "[api].spec.template.spec.containers[0].env" in out and "USSD_CALLBACK_SECRET  (value)" in out
    assert "JWT_SECRET  (secret ref)" in out
    out += names(json.dumps({"PGURL": "postgres://u:FAKE-VALUE-4@h/db", "STRIPE_KEY": "sk_FAKE-VALUE-5"}))
    assert "PGURL" in out and "STRIPE_KEY" in out
    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCFAKEVALUE6=\n-----END PRIVATE KEY-----"
    out += names("HOME=/home/me\nJWT_PRIVATE_KEY=%s\nlower_name=FAKE-VALUE-7\n" % pem)
    assert "JWT_PRIVATE_KEY" in out and "lower_name" in out
    out += names("spec:\n  env:\n  - name: SMTP_PASSWORD\n    value: FAKE-VALUE-8\nstatus: {}\n")
    assert "SMTP_PASSWORD" in out
    assert "FAKE" not in out and "VALUE" not in out and "MIIE" not in out and "postgres" not in out
    assert "no environment names found" in names("nothing here\n")


SAFE = [
    'export PGURL="$(doppler secrets get PGURL --plain -p p -c stg)"; bun run migrate.ts',
    "doppler secrets --only-names -p p -c stg",
    "doppler run -p p -c stg -- bun scripts/check.ts",
    "doppler secrets get KEY --plain -p p -c stg | sha256sum",
    'echo "lines: $(doppler secrets get KEY --plain | wc -l)"',
    "doppler secrets get KEY --plain | grep -q '^sk_live' && echo live",
    "doppler secrets set KEY=x -p p -c stg >/dev/null",
    "doppler secrets set --help | grep -i silent",
    "env FOO=1 python3 x.py",
    "printenv | fleet-env-names",
    "timeout 60 gcloud run services describe api --region r --format=json | fleet-env-names",
    "gcloud run services describe api --format='value(status.url,spec.template.spec.containers[0].image)'",
    "gcloud run services list --project p",
    'gcloud run revisions list --service api --format="value(metadata.name)"',
    "gcloud run services describe api --format=json > /home/me/lanes/a/svc.json",
    "( gcloud run services describe api --format=json ) > svc.json",
    'J=$(gcloud run services describe api --format=json); R=$(echo "$J" | jq -r .status.url); echo "$R"',
    't=$(gcloud auth print-access-token); curl -s -H "Authorization: Bearer $t" -o /dev/null https://x.example',
    'curl -s -o /dev/null -w "%{http_code}" https://firebaseapphosting.googleapis.com/v1beta/$b',
    "curl -s https://firebaseapphosting.googleapis.com/v1beta/$b/rollouts | jq .",
    "python3 - <<'PY'\nprint('printenv; gcloud run services describe api')\nPY\necho done",
    "git commit -m \"$(cat <<'EOF'\nDon't run printenv (it prints values)\nEOF\n)\"",
    "for p in a b; do gcloud run services describe api --project $p --format=json | fleet-env-names; done",
    'case "$1" in a) gcloud run services describe api --format=json | fleet-env-names ;; *) true ;; esac',
    "set -euo pipefail; echo ok",
    "for p in a b; do gcloud run services describe api --project $p --format=json; done | fleet-env-names",
    "while read p; do gcloud run services describe api --project $p --format=json; done < projects.txt > all.json",
    "{ printenv; } > /home/me/lanes/a/env.txt",
    "gcloud run services describe api --format=json | jq .spec > /home/me/lanes/a/spec.json",
    "fleet-env-names < <(gcloud run services describe api --format=json)",
    "command -v jq &> /dev/null && echo has-jq",
    "[[ $v =~ ^(a|b)$ ]] && echo yes",
    "function f { echo hi; }; f",
    "gcloud run services describe api --format='value[separator=\" \"](status.url,status.latestReadyRevisionName)'",
    "gcloud run services describe api --format='table[no-heading](status.url)'",
    "gcloud run services describe api --format=none",
    't=$(gcloud auth print-access-token); curl -s -H "Authorization: Bearer $t" https://x.example/health',
    "time -p ls",
    'curl -s -H "Authorization: Bearer $(gcloud auth print-access-token)" https://x.example/v1/things | jq .',
    'V="$(doppler secrets get K --plain)"; echo "len ${#V} fp $(printf %s "$V" | sha256sum | cut -c1-8)"',
    'V="$(doppler secrets get CORS_ORIGINS --plain)"; echo "www: $(grep -c www <<<"$V")"',
    "ps aux | grep lane",
]
REFUSED = [
    "doppler secrets get KEY --plain -p p -c stg",
    "doppler secrets -p p -c stg --json | jq -r 'to_entries[]|.key'",
    "doppler secrets download --no-file --format json | jq keys",
    "doppler secrets download -p p -c stg",
    "doppler secrets set KEY=x -p p -c stg",
    "doppler run -p p -c stg -- printenv",
    "printenv TOKEN",
    'echo "$(printenv TOKEN)"',
    "env | grep -i token",
    "bash -c 'printenv HOME'",
    "cat /proc/self/environ",
    "export -p",
    "gcloud run services describe api",
    "gcloud run services describe api --format=yaml",
    "gcloud run services list --format=json",
    "gcloud run jobs describe job --format=json | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"status\"])'",
    "gcloud run services describe api --format='value(spec.template.spec.containers[0].env)'",
    "gcloud run services describe api --format='value(spec.template)'",
    "gcloud functions describe fn --gen2",
    "gcloud secrets versions access latest --secret s",
    "gcloud run services describe api --format=json | tee svc.json",
    "gcloud run services describe api --format=json 1>&2",
    "diff <(gcloud run services describe a --format=json) <(gcloud run services describe b --format=json)",
    "curl -s https://run.googleapis.com/v2/projects/p/locations/l/services/api | jq .template",
    "curl -s https://firebaseapphosting.googleapis.com/v1beta/projects/p/locations/l/backends/web/builds | jq .",
    'c() { gcloud run services describe "$1" --format=json | jq .; }; c api',
    'case "$1" in a) printenv ;; *) true ;; esac',
    'J=$(gcloud run services describe api --format=json); echo "$J" | jq .status.url',
    "J=$(gcloud run services describe api --format=json); jq '.spec' <<< \"$J\"",
    "command -v jq &> /dev/null; gcloud run services describe api --format=json | jq .spec",
    "printenv &> /dev/stdout",
    "[[ -n $x && ( -n $y ) ]]; printenv",
    "function f() { :; }; printenv",
    "function f { printenv; }; f",
    "for e in $(printenv); do echo $e; done",
    "for e in $(gcloud run services describe api --format='value(spec.template.spec.containers[0].env)'); do echo $e; done",
    "gcloud run services list --format='value[separator=\",\"](spec.template.spec.containers[0].env)'",
    "gcloud run services describe api --format='value(status.url)' --log-http",
    "tr '\\0' '\\n' < /proc/1234/environ",
    "declare -p STRIPE_SECRET_KEY",
    "firebase apphosting:secrets:access stripe-key",
    "firebase functions:config:get",
    "gcloud auth print-access-token",
    "doppler configure get token --plain",
    'curl -v -H "Authorization: Bearer $t" https://x.example/',
    "curl -s -o /dev/fd/1 https://run.googleapis.com/v2/projects/p/locations/l/services/api",
    "time -p printenv",
    "ps eww 1234",
    "{ printenv; } | jq -R .",
    'V="$(doppler secrets get PAYMENT_PATH --plain)"; echo "PAYMENT_PATH=$V"',
    'V="$(doppler secrets get KEY --plain)"; echo "kind ${V:0:8}"',
]


@pytest.mark.parametrize("command", SAFE)
def test_a_command_that_prints_no_value_passes(command, capsys):
    assert refusals(command) == []
    assert "not read" not in capsys.readouterr().err, "passed because it was read, not because it was not"


@pytest.mark.parametrize("command", REFUSED)
def test_a_command_that_would_print_values_is_refused(command):
    assert refusals(command), command


def test_a_command_it_cannot_read_passes_unless_it_names_a_dump(capsys):
    assert refusals('echo "unclosed') == []
    assert "not read" in capsys.readouterr().err
    assert refusals('printenv "unclosed'), "a command it cannot follow that names a dump is refused"
