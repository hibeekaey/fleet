"""fleet-store: read the shared store straight from the bucket, with the package's own store client (no rclone).

  fleet-store ls PATH [-R] [--include GLOB]...     list PATH's entries (folders end in /); -R lists every file below it
  fleet-store cat FILE                             print one file
  fleet-store grep PATH [--include GLOB]... -- GREP_ARGS...
                                                   grep a fresh local copy of PATH (in ~/.cache/fleet/store-grep);
                                                   matches print as ~/fleet/... paths

PATH is relative to the bucket root (for example ledger/messages); ~/fleet/..., $HOME/fleet/... and /... are
accepted too. It reads with store.credentials from fleet.toml; with store.backend "local" it reads store.path."""

import fnmatch
import os
import shutil
import subprocess
import sys

from . import config

MOUNT = os.path.join(os.path.expanduser("~"), "fleet")


def rel(p):
    for pre in (MOUNT, "~/fleet"):
        if p == pre or p.startswith(pre + "/"):
            p = p[len(pre) :]
    p = p.lstrip("/")
    if ".." in p.split("/"):
        raise SystemExit("fleet-store: .. is not allowed in a path")
    return p


class Bucket:
    """The whole bucket (or the local store folder), read only: list names under a path and read one object."""

    def __init__(self, cfg):
        s = cfg["store"]
        self.root = os.path.realpath(s["path"]) if s["backend"] == "local" else None
        if self.root is None:
            from google.cloud import storage

            client = (
                storage.Client.from_service_account_json(s["credentials"]) if s["credentials"] else storage.Client()
            )
            self.b = client.bucket(s["bucket"])

    def names(self, path, recursive):
        """(entries relative to path, is_folder) under path; folders only when not recursive."""
        pre = path.rstrip("/") + "/" if path else ""
        if self.root is not None:
            base = os.path.join(self.root, pre)
            if recursive:
                for d, _, files in os.walk(base):
                    for f in files:
                        yield os.path.relpath(os.path.join(d, f), base), False
            elif os.path.isdir(base):
                for e in os.scandir(base):
                    yield e.name + ("/" if e.is_dir() else ""), e.is_dir()
            return
        it = self.b.list_blobs(prefix=pre, delimiter=None if recursive else "/")
        for bl in it:
            yield bl.name[len(pre) :], False
        for p in getattr(it, "prefixes", ()) or ():
            yield p[len(pre) :], True

    def read(self, path):
        if self.root is not None:
            with open(os.path.join(self.root, path), "rb") as f:
                return f.read()
        return self.b.blob(path).download_as_bytes()


def parse_filters(args):
    inc, rest, recursive = [], [], False
    while args:
        a = args.pop(0)
        if a == "-R":
            recursive = True
        elif a == "--include" and args:
            inc.append(args.pop(0))
        elif a.startswith("--include="):
            inc.append(a.split("=", 1)[1])
        else:
            rest.append(a)
    return recursive, inc, rest


def keep(name, inc):
    return not inc or any(
        fnmatch.fnmatch(name, g) or fnmatch.fnmatch(os.path.basename(name.rstrip("/")), g) for g in inc
    )


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2 or argv[0] not in ("ls", "cat", "grep"):
        print(__doc__, file=sys.stderr)
        return 2
    cmd, path, args = argv[0], rel(argv[1]), argv[2:]
    b = Bucket(config.load())
    if cmd == "cat":
        sys.stdout.buffer.write(b.read(path))
        return 0
    if cmd == "ls":
        recursive, inc, rest = parse_filters(args)
        if rest:
            print("fleet-store: unknown ls option %s" % rest[0], file=sys.stderr)
            return 2
        for name in sorted(n for n, _ in b.names(path, recursive) if n and keep(n, inc)):
            print(name)
        return 0
    if "--" not in args:
        print(__doc__, file=sys.stderr)
        return 2
    i = args.index("--")
    _, inc, _ = parse_filters(args[:i])
    grep_args = args[i + 1 :]
    if not grep_args:
        print(__doc__, file=sys.stderr)
        return 2
    mirror = os.path.join(os.path.expanduser("~"), ".cache", "fleet", "store-grep")
    dest = os.path.join(mirror, path)
    shutil.rmtree(dest, ignore_errors=True)  # an exact copy every call: nothing stale is matched
    for name, _ in b.names(path, True):
        if not keep(name, inc):
            continue
        out = os.path.join(dest, name)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as f:
            f.write(b.read(path.rstrip("/") + "/" + name if path else name))
    os.makedirs(dest, exist_ok=True)
    r = subprocess.run(["grep", "-r", *grep_args, "--", path or "."], cwd=mirror, capture_output=True, text=True)
    for line in r.stdout.splitlines():
        print(os.path.join(MOUNT, line))
    sys.stderr.write(r.stderr)
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())
