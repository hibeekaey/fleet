"""The ledger store: JSON objects under a prefix, written with compare-and-swap.

gcs: a Cloud Storage bucket (shared across machines). local: a folder (one machine; tests and trials).
The configured store.path is resolved once (it may itself be a link the operator chose); no link below it is followed.
A generation of 0 on write means the object must not exist yet."""

import errno
import fcntl
import hashlib
import json
import os
import stat
import time


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class ReadOnly:
    """The only surface the lane map gets: no write method exists on it."""

    def __init__(self, store):
        self._read, self._list = store.read, store.list

    def read(self, name):
        return self._read(name)

    def list(self, prefix, children=True, after=""):
        return self._list(prefix, children, after)


class GCS:
    def __init__(self, bucket, prefix, credentials=""):
        from google.api_core import exceptions as gx
        from google.cloud import storage

        self._gx = gx
        client = storage.Client.from_service_account_json(credentials) if credentials else storage.Client()
        self.b = client.bucket(bucket)
        self.prefix = prefix

    def read(self, name):
        bl = self.b.blob(self.prefix + name)
        try:
            data = bl.download_as_bytes()
        except self._gx.NotFound:
            raise NotFound(name) from None
        return json.loads(data), bl.generation

    def write(self, name, obj, gen):
        try:
            self.b.blob(self.prefix + name).upload_from_string(
                json.dumps(obj, indent=1), content_type="application/json", if_generation_match=gen
            )
        except self._gx.PreconditionFailed:
            raise Conflict(name) from None

    def delete(self, names):
        for name in names:
            try:
                self.b.blob(self.prefix + name).delete()
            except self._gx.NotFound:
                pass

    def list(self, prefix, children=True, after=""):
        """Names under prefix, from `after` on. Every 1,000 names are one paid call, so a poll names where to start."""
        it = self.b.list_blobs(
            prefix=self.prefix + prefix,
            delimiter="/" if children else None,
            start_offset=self.prefix + after if after else None,
        )
        return sorted(bl.name[len(self.prefix) :] for bl in it)


class Local:
    def __init__(self, path, prefix, create=True):
        self.base = os.path.realpath(path)
        self.root = os.path.join(self.base, prefix)
        if create:
            os.makedirs(self.root, exist_ok=True)
        self.lock = os.path.join(path, ".fleet-store.lock")

    def _p(self, name):
        p = os.path.normpath(os.path.join(self.root, name))
        root = os.path.normpath(self.root)
        if not p.startswith(root + os.sep):
            raise ValueError("name escapes the store: %r" % name)
        d = self.base
        for part in os.path.relpath(p, self.base).split(os.sep):
            d = os.path.join(d, part)
            if os.path.islink(d):
                raise ValueError("symlink in the store: %r" % name)
        return p

    def _open(self, name, directory=False):
        """Open a path below the store, refusing a symlink at every level at open time (no check-then-use gap)."""
        p = self._p(name) if name.strip("/") else os.path.normpath(self.root)
        parts = [x for x in os.path.relpath(p, self.base).split(os.sep) if x not in ("", ".")]
        fd = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for i, part in enumerate(parts):
                last = i == len(parts) - 1
                flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory or not last else 0)
                try:
                    nfd = os.open(part, flags, dir_fd=fd)
                except OSError as e:
                    if e.errno == errno.ELOOP or (
                        e.errno == errno.ENOTDIR and os.path.islink(os.path.join(self.base, *parts[: i + 1]))
                    ):
                        raise ValueError("symlink in the store: %r" % name) from None
                    raise
                os.close(fd)
                fd = nfd
            return fd
        except BaseException:
            os.close(fd)
            raise

    @staticmethod
    def _gen(data):
        return int(hashlib.sha256(data).hexdigest()[:15], 16) or 1

    def read(self, name):
        try:
            with os.fdopen(self._open(name), "rb") as f:
                data = f.read()
        except FileNotFoundError:
            raise NotFound(name) from None
        return json.loads(data), self._gen(data)

    def write(self, name, obj, gen):
        p = self._p(name)
        data = json.dumps(obj, indent=1).encode()
        with open(self.lock, "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                with open(p, "rb") as f:
                    cur = self._gen(f.read())
            except FileNotFoundError:
                cur = 0
            if gen is not None and gen != cur:
                raise Conflict(name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = "%s.tmp%d" % (p, os.getpid())
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, p)

    def delete(self, names):
        for name in names:
            try:
                os.unlink(self._p(name))
            except FileNotFoundError:
                pass

    def list(self, prefix, children=True, after=""):
        try:
            fd = self._open(prefix.rstrip("/"), directory=True)
        except (FileNotFoundError, NotADirectoryError):
            return []
        out = []
        try:
            if children:
                with os.scandir(fd) as it:
                    out = [
                        os.path.join(prefix, e.name)
                        for e in it
                        if e.is_file(follow_symlinks=False) and ".tmp" not in e.name
                    ]
            else:
                pre = prefix.strip("/")
                for d, _, files, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False):
                    out += [
                        os.path.normpath(os.path.join(pre, d, n))
                        for n in files
                        if ".tmp" not in n and stat.S_ISREG(os.stat(n, dir_fd=dfd, follow_symlinks=False).st_mode)
                    ]
        finally:
            os.close(fd)
        return sorted(n for n in out if n >= after)


def open_store(cfg, credentials=None, readonly=False):
    s = cfg["store"]
    if s["backend"] == "local":
        st = Local(s["path"], s["prefix"], create=not readonly)
        return ReadOnly(st) if readonly else st
    st = GCS(s["bucket"], s["prefix"], s["credentials"] if credentials is None else credentials)
    return ReadOnly(st) if readonly else st


def update(store, name, fn, create=False, tries=8):
    """Read-modify-write with compare-and-swap. fn(current or None) returns the new object, or None to skip.
    Returns the written object, None when the object is missing (and create is False) or fn skipped."""
    for _ in range(tries):
        try:
            cur, gen = store.read(name)
        except NotFound:
            if not create:
                return None
            cur, gen = None, 0
        new = fn(cur)
        if new is None:
            return None
        try:
            store.write(name, new, gen)
            return new
        except Conflict:
            time.sleep(0.3)
    raise Conflict("%s kept changing" % name)


def now():
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
