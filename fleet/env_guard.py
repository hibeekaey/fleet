"""Finds the parts of a shell command that would print environment or secret values into a lane's session.

A lane's session is a transcript: whatever a command prints stays in it. A command that dumps a cloud resource (a
Cloud Run service, an App Hosting build), reads secrets (doppler, Secret Manager) or prints the process environment
shows values, however its output is then filtered: a filter drops what its author thought of (`config.env`) and keeps
what they did not (`config.effectiveEnv`), and a name filter matches a secret's name too. So the check is where such
a command's standard output goes, not what reads it:

- into `fleet-env-names` (the names-only helper), straight from the command: passes;
- into a program that prints only a count or a digest of what it reads (wc, sha256sum and the like, grep -q or -c),
  straight from the command: passes, since a hash or a line count is how a lane checks a value without seeing it;
- into a file, /dev/null, or a variable (`X=$(...)`, `export X="$(...)"`): passes, since nothing is printed;
- anywhere else (the screen, a pipe into jq, python, grep or tee, an argument, stderr): refused.

It is a seatbelt against accidents, not a sandbox: a value captured in a file or variable and printed by a later
command is not followed, and a command it cannot read passes (refusals() returns [] and says why on stderr)."""

import os
import re
import sys

HELPER = "fleet-env-names"
SAFE_SINKS = ("file", "helper", "capture")

# --------------------------------------------------------------------------------------------------------------------
# A small shell reader: words, operators and redirections, with $(...), `...`, <(...) and heredocs.


class Word:
    def __init__(self, text, subs, whole_sub):
        self.text = text  # quotes removed; a substitution stays as its source text
        self.subs = subs  # [(kind, script)]: kind "cmd" for $(...) and `...`, "proc" for <(...) and >(...)
        self.whole_sub = whole_sub  # NAME=$(...): the word assigns exactly one substitution, so its output is kept


class Op:
    def __init__(self, op):
        self.op = op


class Redir:
    def __init__(self, fd, op, target):
        self.fd, self.op, self.target = fd, op, target  # target: a Word, or the text after >& / <&


META = set("|&;()<> \t\n")


class Reader:
    def __init__(self, s, pos=0, stop=None):
        self.s, self.i, self.stop = s, pos, stop  # stop: ")" or "`" for a nested substitution
        self.heredocs = []  # (delimiter, strip tabs) waiting for the end of the line

    def error(self, why):
        raise ValueError("%s at %d" % (why, self.i))

    def tokens(self):
        out, s = [], self.s
        while True:
            if self.i >= len(s):
                if self.stop:
                    self.error("unclosed " + self.stop)
                return out
            c = s[self.i]
            if self.stop == "`" and c == "`":
                self.i += 1
                return out
            if c in " \t":
                self.i += 1
            elif c == "\\" and s[self.i + 1 : self.i + 2] == "\n":
                self.i += 2
            elif c == "\n":
                self.i += 1
                out.append(Op("\n"))
                self.skip_heredocs()
            elif c == "#":
                while self.i < len(s) and s[self.i] != "\n":
                    self.i += 1
            elif c == ")" and self.stop == ")":
                self.i += 1
                return out
            elif c in "|&;()":
                for op in ("||", "|&", "&&", ";;", "&>>", "&>", "|", "&", ";", "(", ")"):
                    if s.startswith(op, self.i):
                        if op.startswith("&>"):
                            self.i += len(op)
                            out.append(Redir("1", op, self.word()))
                        else:
                            self.i += len(op)
                            out.append(Op(op))
                        break
            elif c in "<>":
                out.append(self.redir(""))
            else:
                m = re.match(r"\d+(?=[<>])", s[self.i :])
                if m:
                    self.i += m.end()
                    out.append(self.redir(m.group()))
                else:
                    out.append(self.word())

    def redir(self, fd):
        s = self.s
        if s.startswith("<(", self.i) or s.startswith(">(", self.i):
            return self.word()  # a process substitution is a word
        for op in ("<<<", "<<-", "<<", ">>", ">&", "<&", ">|", "<>", ">", "<"):
            if s.startswith(op, self.i):
                self.i += len(op)
                break
        while self.i < len(s) and s[self.i] in " \t":
            self.i += 1
        if op in (">&", "<&"):
            m = re.match(r"[0-9-]+", s[self.i :])
            if m:
                self.i += m.end()
                return Redir(fd or ("1" if op == ">&" else "0"), op, m.group())
            return Redir(fd or "1", "&>", self.word())  # >&file is &>file
        target = self.word()
        if op in ("<<", "<<-"):
            self.heredocs.append((target.text, op == "<<-"))
        return Redir(fd or ("0" if op[0] == "<" else "1"), op, target)

    def skip_heredocs(self):
        s = self.s
        for delim, strip in self.heredocs:
            while self.i < len(s):
                end = s.find("\n", self.i)
                line = s[self.i : end if end >= 0 else len(s)]
                self.i = end + 1 if end >= 0 else len(s)
                if (line.lstrip("\t") if strip else line) == delim:
                    break
        self.heredocs = []

    def sub(self, kind, closer):
        r = Reader(self.s, self.i, closer)
        r.tokens()
        script = self.s[self.i : r.i - 1]
        self.i = r.i
        return (kind, script)

    def word(self):
        s, text, subs, parts = self.s, [], [], []  # parts: "sub" or "lit" pieces, to tell a whole substitution
        if self.i >= len(s) or s[self.i] in META and not (s[self.i] in "<>" and s[self.i + 1 : self.i + 2] == "("):
            self.error("expected a word")
        while self.i < len(s):
            c = s[self.i]
            if c in "<>" and s[self.i + 1 : self.i + 2] == "(":
                self.i += 2
                subs.append(self.sub("proc", ")"))
                text.append("<(...)")
                parts.append("lit")
            elif c in META or (c == "`" and self.stop == "`"):
                break
            elif c == "\\":
                text.append(s[self.i + 1 : self.i + 2])
                parts.append("lit")
                self.i += 2
            elif c == "'":
                end = s.find("'", self.i + 1)
                if end < 0:
                    self.error("unclosed '")
                text.append(s[self.i + 1 : end])
                parts.append("lit")
                self.i = end + 1
            elif c == "$" and s.startswith("$'", self.i):
                j = self.i + 2
                while j < len(s) and s[j] != "'":
                    j += 2 if s[j] == "\\" else 1
                text.append(s[self.i + 2 : j])
                parts.append("lit")
                self.i = j + 1
            elif c == '"':
                self.i += 1
                while True:
                    if self.i >= len(s):
                        self.error('unclosed "')
                    c = s[self.i]
                    if c == '"':
                        self.i += 1
                        break
                    if c == "\\":
                        text.append(s[self.i + 1 : self.i + 2])
                        parts.append("lit")
                        self.i += 2
                    elif c == "$" or c == "`":
                        self.dollar(text, subs, parts)
                    else:
                        text.append(c)
                        parts.append("lit")
                        self.i += 1
            elif c == "$" or c == "`":
                self.dollar(text, subs, parts)
            else:
                text.append(c)
                parts.append("lit")
                self.i += 1
        joined = "".join(text)
        m = re.match(r"[A-Za-z_][A-Za-z0-9_]*\+?=", joined)
        return Word(joined, subs, bool(m) and parts[len(m.group()) :] == ["sub"])

    def dollar(self, text, subs, parts):
        s = self.s
        if s.startswith("$((", self.i):
            depth, j = 0, self.i + 1
            while j < len(s):
                depth += {"(": 1, ")": -1}.get(s[j], 0)
                j += 1
                if depth == 0:
                    break
            text.append(s[self.i : j])
            parts.append("lit")
            self.i = j
        elif s.startswith("$(", self.i):
            self.i += 2
            subs.append(self.sub("cmd", ")"))
            text.append("$(%s)" % subs[-1][1])
            parts.append("sub")
        elif s[self.i] == "`":
            self.i += 1
            subs.append(self.sub("cmd", "`"))
            text.append("`%s`" % subs[-1][1])
            parts.append("sub")
        elif s.startswith("${", self.i):
            end = s.find("}", self.i)
            end = len(s) - 1 if end < 0 else end
            text.append(s[self.i : end + 1])
            parts.append("lit")
            self.i = end + 1
        else:
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9#?$!@*-])?", s[self.i :])
            text.append(m.group())
            parts.append("lit")
            self.i += m.end()


# --------------------------------------------------------------------------------------------------------------------
# Commands, pipelines and where each command's output goes.

RESERVED = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}", "time", "esac", "in"}


class Simple:
    def __init__(self):
        self.words, self.redirs = [], []


class Group:
    def __init__(self, items):
        self.items, self.redirs = items, []  # items: the list inside ( ... )


def commands(tokens):
    """The token list as [pipeline], each pipeline a [Simple | Group]; separators between pipelines are dropped."""
    pipelines, pipe, cur, i = [], [], None, 0

    def close_cmd():
        nonlocal cur
        if cur is not None and (not isinstance(cur, Simple) or cur.words or cur.redirs):
            pipe.append(cur)
        cur = None

    def close_pipe():
        nonlocal pipe
        close_cmd()
        if pipe:
            pipelines.append(pipe)
        pipe = []

    while i < len(tokens):
        t = tokens[i]
        if isinstance(t, Op):
            if t.op in ("|", "|&"):
                close_cmd()
            elif t.op == "(" and i + 1 < len(tokens) and isinstance(tokens[i + 1], Op) and tokens[i + 1].op == ")":
                if not (isinstance(cur, Simple) and len(cur.words) == 1 and not cur.redirs):
                    raise ValueError("() after more than a name")
                cur = None  # name() { body }: the body's commands are read as they come
                i += 2
                continue
            elif t.op == "(":
                depth, j = 1, i + 1
                while j < len(tokens) and depth:
                    if isinstance(tokens[j], Op):
                        depth += {"(": 1, ")": -1}.get(tokens[j].op, 0)
                    j += 1
                if depth:
                    raise ValueError("unclosed (")
                close_cmd()
                cur = Group(commands(tokens[i + 1 : j - 1]))
                i = j
                continue
            elif t.op == ")":
                raise ValueError("unmatched )")
            else:
                close_pipe()
        elif isinstance(t, Redir):
            if cur is None:
                cur = Simple()
            cur.redirs.append(t)
        else:
            if cur is None:
                cur = Simple()
            if isinstance(cur, Simple) and not cur.words and t.text in RESERVED:
                pass  # a keyword before a command: the command is what follows
            elif isinstance(cur, Simple) and not cur.words and t.text == "case":
                i = case_bodies(tokens, i, pipelines)
                continue
            elif isinstance(cur, Simple) and not cur.words and t.text in ("for", "select"):
                while i < len(tokens) and not (isinstance(tokens[i], Op) and tokens[i].op in (";", "\n")):
                    i += 1  # `for x in a b c`: words, not a command
                continue
            elif isinstance(cur, Group):
                raise ValueError("a word after )")
            else:
                cur.words.append(t)
        i += 1
    close_pipe()
    return pipelines


def is_word(t, *texts):
    return isinstance(t, Word) and t.text in texts


def case_bodies(tokens, i, pipelines):
    """Reads `case WORD in PATTERN) BODY ;; ... esac` from tokens[i] (the word case): each body's pipelines are added
    to pipelines. Returns the index after esac."""
    while i < len(tokens) and not is_word(tokens[i], "in"):
        i += 1
    i += 1
    while i < len(tokens):
        while i < len(tokens) and isinstance(tokens[i], Op) and tokens[i].op in ("\n", ";"):
            i += 1
        if i >= len(tokens) or is_word(tokens[i], "esac"):
            return i + 1
        while i < len(tokens) and not (isinstance(tokens[i], Op) and tokens[i].op == ")"):
            i += 1  # the pattern
        i += 1
        body, depth = [], 0
        while i < len(tokens):
            t = tokens[i]
            if isinstance(t, Op) and t.op == ";;" and not depth:
                i += 1
                break
            if is_word(t, "esac") and not depth and (not body or isinstance(body[-1], Op)):
                break
            if is_word(t, "case"):
                depth += 1
            elif is_word(t, "esac"):
                depth -= 1
            body.append(t)
            i += 1
        pipelines.extend(commands(body))
    raise ValueError("unclosed case")


def out_sink(redirs, sink):
    """Where standard output goes after the command's own redirections, given where it would go without them."""
    for r in redirs:
        if r.fd != "1" or r.op[0] == "<":
            continue
        if r.op == ">&":
            if r.target == "2":
                sink = "tty"  # stderr is shown in the session too
            elif r.target == "-":
                sink = "file"
            continue
        target = r.target.text if isinstance(r.target, Word) else str(r.target)
        sink = "tty" if target in ("/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/fd/1", "/dev/fd/2") else "file"
    return sink


def base(w):
    return os.path.basename(w)


def core(argv):
    """argv with leading assignments and wrappers (timeout, nice, env, sudo, xargs, doppler run --) taken off, plus
    any inner script a wrapper runs (bash -c, doppler run --command) and a reason when the wrapper itself prints."""
    a = list(argv)
    while a:
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*\+?=", a[0]):
            a.pop(0)
            continue
        b = base(a[0])
        if b == "timeout":
            a.pop(0)
            while a and a[0].startswith("-"):
                o = a.pop(0)
                if o in ("-s", "-k", "--signal", "--kill-after") and a:
                    a.pop(0)
            a = a[1:]  # the duration
        elif b == "nice":
            a.pop(0)
            if a and a[0] == "-n":
                a = a[2:]
            elif a and a[0].startswith("-"):
                a.pop(0)
        elif b in ("nohup", "exec", "builtin", "command", "stdbuf", "sudo", "xargs", "time", "watch"):
            takes = {
                "stdbuf": ("-i", "-o", "-e"),
                "sudo": ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"),
                "xargs": ("-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"),
                "watch": ("-n", "-d"),
            }.get(b, ())
            a.pop(0)
            while a and a[0].startswith("-") and a[0] != "--":
                o = a.pop(0)
                if o in takes and a:
                    a.pop(0)
            if a and a[0] == "--":
                a.pop(0)
        elif b == "env":
            a.pop(0)
            while a and (a[0].startswith("-") or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", a[0])):
                o = a.pop(0)
                if o in ("-S", "--split-string") and a:
                    return a[1:], a[0], None
                if o in ("-u", "--unset", "-C", "--chdir") and a:
                    a.pop(0)
                if o == "--":
                    break
            if not a:
                return [], None, "`env` with no command prints the whole environment"
        elif b in ("bash", "sh", "zsh", "dash", "ksh"):
            for j, w in enumerate(a[1:], 1):
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", w) and j + 1 < len(a):
                    return [], a[j + 1], None
                if not w.startswith("-"):
                    break
            return a, None, None
        elif b == "doppler" and len(a) > 1 and a[1] == "run":
            if "--" in a:
                a = a[a.index("--") + 1 :]
                continue
            for j, w in enumerate(a):
                if w == "--command" and j + 1 < len(a):
                    return [], a[j + 1], None
                if w.startswith("--command="):
                    return [], w.split("=", 1)[1], None
            return [], None, None
        elif b == "eval":
            return [], " ".join(a[1:]), None
        else:
            return a, None, None
    return [], None, None


GCLOUD_VALUE_FLAGS = {
    "--project",
    "--account",
    "--configuration",
    "--impersonate-service-account",
    "--verbosity",
    "--format",
    "--billing-project",
    "--region",
    "--zone",
    "--location",
}
DUMP_FORMATS = {"json", "yaml", "flattened", "export", "default", "object", "config", "diff", "text", "multi", "list"}
WIDE_FIELDS = {"", "spec", "template", "containers", "container", "config", "serviceconfig", "buildconfig"}


def flag(argv, name):
    for j, w in enumerate(argv):
        if w == name and j + 1 < len(argv):
            return argv[j + 1]
        if w.startswith(name + "="):
            return w.split("=", 1)[1]
    return None


def wide_projection(fields):
    """True when a format's field list can show an env value: an env or secret field, or a whole container, template
    or spec (which holds the env)."""
    if re.search(r"env|secret", fields, re.I):
        return True
    depth, cur, parts = 0, "", []
    for c in fields:
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(c, 0)
        if c == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    parts.append(cur)
    for p in parts:
        key = re.sub(r"\.[a-z_]+\([^)]*\)", "", p.split(":")[0]).strip()
        last = re.sub(r"\[[^\]]*\]", "", key.split(".")[-1]).lower()
        if last in WIDE_FIELDS:
            return True
    return False


def gcloud_reason(argv):
    path, j = [], 1
    while j < len(argv) and len(path) < 6:
        w = argv[j]
        if w.startswith("-"):
            j += 2 if w in GCLOUD_VALUE_FLAGS else 1
            continue
        path.append(w)
        j += 1
    if path and path[0] in ("alpha", "beta"):
        path = path[1:]
    if path[:3] == ["secrets", "versions", "access"]:
        return "`gcloud secrets versions access` prints a secret value"
    if not path or path[0] not in ("run", "functions", "app", "apphosting", "firebase"):
        return None
    verb = next((w for w in path[1:] if w in ("describe", "list", "export")), None)
    if not verb:
        return None
    fmt = flag(argv, "--format")
    flatten = flag(argv, "--flatten") or ""
    what = "`gcloud %s %s`" % (" ".join(path[: path.index(verb)]), verb)
    if re.search(r"env|secret", flatten, re.I):
        return what + " flattened on env shows env values"
    if fmt is None:
        return None if verb == "list" else what + " prints the resource, env values included"
    m = re.match(r"\s*([a-z-]*)\s*(?:\((.*)\))?", fmt, re.S)
    name, fields = m.group(1).lower(), m.group(2)
    if fields is not None:
        return what + " --format=%s shows env values" % fmt if wide_projection(fields) else None
    if name in DUMP_FORMATS or not name:
        return what + " --format=%s prints the resource, env values included" % (fmt or "''")
    return what + " --format=%s with no field list prints the resource" % fmt if verb != "list" else None


API_HOSTS = ("firebaseapphosting.googleapis.com", "run.googleapis.com", "cloudfunctions.googleapis.com")
API_HOSTS += ("appengine.googleapis.com",)
API_PARTS = {"builds", "services", "revisions", "jobs", "executions", "functions", "versions", "operations"}
API_PARTS |= {"workerpools", "tasks"}
SAFE_TAILS = {"traffic", "rollouts", "domains", "backends", "locations"}  # resources that hold no env


def url_reason(u):
    m = re.match(r"https?://([^/:?#]+)[^/?#]*(/[^?#]*)?", u)
    if not m:
        return None
    host, path = m.group(1).lower(), m.group(2) or "/"
    if host in API_HOSTS or host.endswith("-run.googleapis.com"):
        segs = [p for p in path.split("/") if p]
        if segs and segs[-1].lower() in SAFE_TAILS:
            return None
        if "$" in path or "`" in path or {p.lower() for p in segs} & API_PARTS:
            return "reading %s%s returns the resource, env values included" % (host, path)
    if host == "secretmanager.googleapis.com" and (":access" in path or "$" in path):
        return "reading a Secret Manager version returns its value"
    if host == "api.doppler.com" and re.search(r"/configs/config/secrets?(/download)?/?\Z", path):
        return "the Doppler secrets API returns values"
    return None


def http_reason(argv):
    """(reason, writes_a_file) for curl, wget, http and xh."""
    b = base(argv[0])
    reasons = [r for r in (url_reason(w) for w in argv[1:]) if r]
    if not reasons:
        return None, False
    to_file = b == "wget"  # wget saves to a file unless told -O -
    for j, w in enumerate(argv[1:], 1):
        nxt = argv[j + 1] if j + 1 < len(argv) else ""
        val = None
        if b == "curl":
            if w in ("-o", "--output"):
                val = nxt
            elif w.startswith("--output="):
                val = w.split("=", 1)[1]
            elif re.fullmatch(r"-[a-zA-Z]*o.*", w) and not w.startswith("--"):
                rest = w[w.index("o") + 1 :]
                val = rest or nxt
            elif w in ("-O", "--remote-name") or w.startswith("-") and not w.startswith("--") and "O" in w:
                to_file = True
        elif b == "wget":
            if w in ("-O", "--output-document"):
                val = nxt
            elif w.startswith("--output-document="):
                val = w.split("=", 1)[1]
            elif re.fullmatch(r"-[a-zA-Z]*O.*", w):
                val = w[w.index("O") + 1 :] or nxt
        elif w in ("-o", "--output", "-d", "--download"):
            to_file = True
        if val is not None:
            to_file = val not in ("-", "/dev/stdout", "/dev/stderr")
    return reasons[0], to_file


def doppler_reason(argv):
    path, j = [], 1
    takes = {"-p", "--project", "-c", "--config", "-t", "--token", "--scope", "--configuration", "--api-host"}
    while j < len(argv):
        w = argv[j]
        if w.startswith("-"):
            j += 2 if w in takes else 1
            continue
        path.append(w)
        j += 1
    if not path or path[0] not in ("secrets", "secret"):
        return None
    if "--only-names" in argv:
        return None
    sub = path[1] if len(path) > 1 else ""
    if sub in ("", "get", "set", "delete", "upload", "substitute", "download"):
        what = "`doppler secrets%s`" % (" " + sub if sub else "")
        if sub == "download" and "--no-file" not in argv:
            return what + " writes every value to a file; read names with --only-names, or values in a script"
        return what + " prints secret values"
    return None


def shell_reason(argv):
    b = base(argv[0])
    if b == "printenv":
        return "`printenv` prints environment values"
    if b == "export" and all(w in ("-p",) for w in argv[1:]):
        return "`export` with no names prints the environment"
    if b in ("declare", "typeset") and argv[1:] and all(re.fullmatch(r"-[a-zA-Z]*[px][a-zA-Z]*", w) for w in argv[1:]):
        return "`%s %s` prints variables and their values" % (b, " ".join(argv[1:]))
    if b in ("declare", "typeset") and not argv[1:]:
        return "`%s` with no names prints every variable" % b
    if b == "set" and len(argv) == 1:
        return "`set` with no arguments prints every variable"
    if any(re.fullmatch(r"/proc/[^/]+/environ", w) for w in argv[1:]):
        return "a process's environ file holds its environment values"
    return None


REDUCERS = {"wc", "sha1sum", "sha224sum", "sha256sum", "sha384sum", "sha512sum", "md5sum", "b2sum", "cksum"}


def is_helper(cmd):
    """True when cmd reads its input and prints names, a count or a digest only, never the input itself."""
    if not isinstance(cmd, Simple):
        return False
    argv, inner, _ = core([w.text for w in cmd.words])
    if not argv or inner is not None:
        return False
    b = base(argv[0])
    if b == HELPER or argv[:3] in (["python3", "-m", "fleet.env_names"], ["python", "-m", "fleet.env_names"]):
        return True
    if b in REDUCERS:
        return True
    opts = [w for w in argv[1:] if w.startswith("-") and not w.startswith("--")]
    return b in ("grep", "egrep", "fgrep") and (
        any(w in ("--quiet", "--silent", "--count") for w in argv[1:]) or any(set(o[1:]) & set("qc") for o in opts)
    )


def check(script, sink, found, depth=0):
    if depth > 8:
        raise ValueError("nested too deep")
    for pipe in commands(Reader(script).tokens()):
        check_pipeline(pipe, sink, found, depth)


def check_pipeline(pipe, sink, found, depth):
    for k, cmd in enumerate(pipe):
        natural = sink if k == len(pipe) - 1 else ("helper" if is_helper(pipe[k + 1]) else "pipe")
        out = out_sink(cmd.redirs, natural)
        if isinstance(cmd, Group):
            for inner in cmd.items:
                check_pipeline(inner, out, found, depth)
        else:
            check_simple(cmd, out, found, depth)


def check_simple(cmd, out, found, depth):
    for w in cmd.words:
        for kind, script in w.subs:
            check(script, "capture" if kind == "cmd" and w.whole_sub else "pipe", found, depth + 1)
    for r in cmd.redirs:
        if isinstance(r.target, Word):
            for _kind, script in r.target.subs:
                check(script, "pipe", found, depth + 1)
    argv, inner, reason = core([w.text for w in cmd.words])
    if inner is not None:
        check(inner, out, found, depth + 1)
        return
    if reason is None and argv and not {"--help", "-h", "help"} & set(argv[1:]):
        b = base(argv[0])
        if b == "gcloud":
            reason = gcloud_reason(argv)
        elif b in ("curl", "wget", "http", "https", "xh"):
            reason, to_file = http_reason(argv)
            if to_file and out not in ("helper",):
                out = "file"
        elif b == "doppler":
            reason = doppler_reason(argv)
        else:
            reason = shell_reason(argv)
    if reason and out not in SAFE_SINKS:
        where = {"tty": "the session", "pipe": "another program"}[out]
        found.append("%s, and its output goes to %s" % (reason, where))


def refusals(command):
    """Why the command would print env or secret values into the session: [] when it would not, or when it cannot be
    read (said on stderr; a guard that cannot read a command never blocks it)."""
    found = []
    try:
        check(command, "tty", found)
    except (ValueError, IndexError, RecursionError) as e:
        print("fleet-lane-guard: command not read (%s); passed" % e, file=sys.stderr)
        return []
    return list(dict.fromkeys(found))
