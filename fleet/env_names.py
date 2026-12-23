"""fleet-env-names: reads a resource or environment dump on stdin and prints only the variable names, never a value.

The lane guard lets a command that would print env values run only when its output goes straight into this helper:

    gcloud run services describe api --region us-central1 --format=json | fleet-env-names
    curl -s -H "Authorization: Bearer $t" https://firebaseapphosting.googleapis.com/v1beta/$build | fleet-env-names
    doppler secrets download --no-file --format json | fleet-env-names
    printenv | fleet-env-names

JSON (a Cloud Run service, job or revision, an App Hosting build, a Cloud Function, a Doppler download, or a list of
them) is read for its env lists and maps: env, effectiveEnv, environmentVariables, secretEnvironmentVariables and the
like. Each name prints under where it was found, with "secret ref" when the value comes from a secret store and
"value" when it is held in place. Other text is read for NAME=value lines, `name:` entries under an env block and the
first column of a Doppler table. Nothing else from the input is printed."""

import json
import re
import sys

ENV_KEYS = {
    "env",
    "envs",
    "effectiveenv",
    "environmentvariables",
    "envvariables",
    "secretenvironmentvariables",
    "buildenvironmentvariables",
    "runtimeenvironmentvariables",
}
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}\Z")
UPPER = re.compile(r"[A-Z_][A-Z0-9_]*\Z")
# A name read from plain text must be one case: a line of a multi-line value (a PEM key) can look like NAME=value,
# and its mixed-case "name" would be part of the secret.
TEXT_NAME = re.compile(r"(?:[A-Z_][A-Z0-9_]{0,63}|[a-z_][a-z0-9_]{0,63})\Z")
REF_KEYS = ("valueFrom", "valueSource", "secret", "secretKeyRef")


def safe(name):
    return name if isinstance(name, str) and NAME.match(name) else "<a name that is not a plain variable name>"


def env_items(v):
    """(name, kind) for an env list or map."""
    if isinstance(v, dict):
        for k, x in v.items():
            yield safe(k), "secret ref" if isinstance(x, dict) and any(r in x for r in REF_KEYS) else "value"
    elif isinstance(v, list):
        for x in v:
            if isinstance(x, dict):
                n = next((x[k] for k in ("name", "variable", "key") if isinstance(x.get(k), str)), None)
                yield safe(n), "secret ref" if any(r in x for r in REF_KEYS) else "value"
            elif isinstance(x, str) and "=" in x:  # NAME=value, as Cloud Build writes env
                yield safe(x.split("=", 1)[0]), "value"


def label(x, i):
    if isinstance(x, dict):
        md = x.get("metadata")
        n = md.get("name") if isinstance(md, dict) else None
        n = n if isinstance(n, str) else x.get("name") if isinstance(x.get("name"), str) else None
        if n:
            return "[%s]" % safe(n.rsplit("/", 1)[-1])
    return "[%d]" % i


def walk(d, where, out):
    if isinstance(d, dict):
        for k, v in d.items():
            here = "%s.%s" % (where, k) if where else k
            if isinstance(k, str) and k.lower() in ENV_KEYS and isinstance(v, (list, dict)):
                out.setdefault(here, []).extend(env_items(v))
            else:
                walk(v, here, out)
    elif isinstance(d, list):
        for i, x in enumerate(d):
            walk(x, where + label(x, i), out)


def from_json(d):
    out = {}
    if isinstance(d, dict) and d and all(isinstance(k, str) and UPPER.match(k) for k in d):
        out["(top level)"] = [(k, "value") for k in d]  # a Doppler download, or a plain NAME: value map
        return out
    walk(d, "", out)
    return out


def from_text(text):
    names, block = [], None

    def add(n):
        if TEXT_NAME.match(n):
            names.append((n, "value"))

    for line in text.splitlines():
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        m = re.match(r"(?:export\s+|declare\s+-x\s+)?([A-Za-z_][A-Za-z0-9_]*)=", s)
        if m:
            add(m.group(1))
            continue
        m = re.search(r"\.(?:env|effectiveEnv)\[\d+\]\.(?:name|variable):\s*(\S+)\Z", s)
        if m:  # --format=flattened
            add(m.group(1))
            continue
        if s.startswith("\u2502"):  # a Doppler table row: | NAME | VALUE | ...
            cell = s.strip("\u2502").split("\u2502")[0].strip()
            if UPPER.match(cell) and cell != "NAME":
                add(cell)
            continue
        m = re.match(r"([A-Za-z]+):\s*\Z", s)
        if m:
            block = indent if m.group(1).lower() in ENV_KEYS else None
            continue
        if block is not None and s and (indent < block or indent == block and not s.startswith("-")):
            block = None  # YAML may write a list at its key's indent
        if block is not None:
            m = re.match(r"-?\s*(?:name|variable|key):\s*(\S+)\Z", s) or re.match(r"([A-Z_][A-Z0-9_]*):", s)
            if m:
                add(m.group(1))
    return {"(text)": names} if names else {}


def documents(data):
    """The JSON documents in data, one after another (a loop prints one per pass); ValueError if it is not JSON."""
    dec, i, docs = json.JSONDecoder(), 0, []
    while True:
        while i < len(data) and data[i].isspace():
            i += 1
        if i >= len(data):
            break
        doc, i = dec.raw_decode(data, i)
        docs.append(doc)
    if not docs:
        raise ValueError("empty")
    return docs


def main(argv=None):
    data = sys.stdin.read()
    try:
        try:
            docs = documents(data)
        except ValueError:
            found = from_text(data)
        else:
            found = {}
            for d in docs:
                for where, items in from_json(d).items():
                    found.setdefault(where, []).extend(items)
    except RecursionError:
        print("# input nested too deep to read; values not shown")
        return 0
    total = 0
    for where, items in found.items():
        seen = dict.fromkeys(items)
        print("# " + where)
        for name, kind in seen:
            print("  %s  (%s)" % (name, kind))
        total += len(seen)
    if total:
        print("# %d names; values not shown" % total)
    else:
        print("# no environment names found in %d bytes of input; values not shown" % len(data))
        print("# (gcloud: pass --format=json; doppler: --json or download --no-file --format json)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
