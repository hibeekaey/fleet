"""Finds the parts of a shell command that would print environment or secret values into a lane's session.

A lane's session is a transcript: whatever a command prints stays in it. A command that dumps a cloud resource (a
Cloud Run service, an App Hosting build), reads secrets (doppler, Secret Manager, firebase) or prints the process
environment shows values, however its output is then filtered: a filter drops what its author thought of
(`config.env`) and keeps what they did not (`config.effectiveEnv`), and a name filter matches a secret's name too. So
the check is where such a command's output ends up, not what reads it on the way. Data flows down a pipeline: jq,
python, tee or grep pass on what they read, so a dump reaches wherever the last of them writes.

- straight into `fleet-env-names` (names only) or a program that prints only a count or a digest (wc, sha256sum,
  grep -q or -c): passes, since a hash or a count is how a lane checks a value without seeing it;
- into a file or /dev/null (`> file`, `curl -o file`), or into a variable (`X=$(...)`): passes, nothing is printed;
- the screen or stderr: refused.

A variable that captured a dump is followed within the command: echo, printf, jq, python and the like refuse to show
it, while curl -H "Authorization: Bearer $t" or [ -n "$J" ] use it without showing it. The same goes for a
substitution in an argument. It is a seatbelt against accidents, not a sandbox: a value kept in a file and printed by
a later command is not followed. A command it cannot read is refused when it names such a source, and passes (said on
stderr) when it does not."""

import os
import re
import sys

HELPER = "fleet-env-names"
SAFE_SINKS = ("file", "helper", "capture")

# --------------------------------------------------------------------------------------------------------------------
# A small shell reader: words, operators and redirections, with $(...), `...`, <(...) and heredocs.


class Word:
    def __init__(self, text, subs, whole_sub, bare=None):
        self.text = text  # quotes removed; a substitution stays as its source text
        self.bare = text if bare is None else bare  # the same with each substitution's source left out
        self.subs = subs  # [(kind, script)]: kind "cmd" for $(...) and `...`, "proc" for <(...) and >(...)
        self.whole_sub = whole_sub  # NAME=$(...): the word assigns exactly one substitution, so its output is kept


class Op:
    def __init__(self, op):
        self.op = op


class Redir:
    def __init__(self, fd, op, target):
        self.fd, self.op, self.target = fd, op, target  # target: a Word, or the text after >& / <&


META = set("|&;()<> \t\n")
FD = re.compile(r"\d+(?=[<>])")
DUP = re.compile(r"[0-9-]+")
NAMEVAR = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9#?$!@*-])?")
TEST_END = re.compile(r"\]\](?=[\s;&|)]|\Z)")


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
                            self.blanks()
                            out.append(Redir("1", op, self.word()))
                        else:
                            self.i += len(op)
                            out.append(Op(op))
                        break
            elif c in "<>":
                out.append(self.redir(""))
            elif s.startswith("[[", self.i) and s[self.i + 2 : self.i + 3] in (" ", "\t", "\n"):
                m = TEST_END.search(s, self.i)  # [[ ... ]] is a test: it prints nothing, and its ( ) are not groups
                if not m:
                    self.error("unclosed [[")
                out.append(Word(s[self.i : m.end()], [], False))
                self.i = m.end()
            else:
                m = FD.match(s, self.i)
                if m:
                    self.i = m.end()
                    out.append(self.redir(m.group()))
                else:
                    out.append(self.word())

    def blanks(self):
        while self.i < len(self.s) and self.s[self.i] in " \t":
            self.i += 1

    def redir(self, fd):
        s = self.s
        if s.startswith("<(", self.i) or s.startswith(">(", self.i):
            return self.word()  # a process substitution is a word
        for op in ("<<<", "<<-", "<<", ">>", ">&", "<&", ">|", "<>", ">", "<"):
            if s.startswith(op, self.i):
                self.i += len(op)
                break
        self.blanks()
        if op in (">&", "<&"):
            m = DUP.match(s, self.i)
            if m:
                self.i = m.end()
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
        bare = "".join("\0" if k == "sub" else t for t, k in zip(text, parts, strict=True))
        m = re.match(r"[A-Za-z_][A-Za-z0-9_]*\+?=", joined)
        return Word(joined, subs, bool(m) and parts[len(m.group()) :] == ["sub"], bare)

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
            m = NAMEVAR.match(s, self.i)
            text.append(m.group())
            parts.append("lit")
            self.i = m.end()


# --------------------------------------------------------------------------------------------------------------------
# Commands, pipelines and where each command's output goes.

OPENERS = {"{": "}", "for": "done", "select": "done", "while": "done", "until": "done", "if": "fi", "case": "esac"}
CLOSERS = {"}", "done", "fi", "esac"}
RESERVED = {"then", "else", "elif", "do", "!", "time"}  # before a command; the command is what follows


class Simple:
    def __init__(self):
        self.words, self.redirs = [], []


class Group:
    def __init__(self, items, head=()):
        self.items, self.redirs = items, []  # items: the pipelines inside ( ), { }, a loop, an if or a case
        self.head = list(head)  # words read but not run: a for loop's list


def is_word(t, *texts):
    return isinstance(t, Word) and t.text in texts


def at_start(tokens, j):
    """True when tokens[j] stands where a command starts."""
    if j == 0:
        return True
    p = tokens[j - 1]
    if isinstance(p, Op):
        return True
    if isinstance(p, Word) and (p.text in RESERVED or p.text == "{"):
        return True
    return j >= 2 and is_word(tokens[j - 2], "function")  # function NAME {


def block_end(tokens, i):
    depth = 0
    for j in range(i, len(tokens)):
        t = tokens[j]
        if isinstance(t, Word) and at_start(tokens, j):
            if t.text in OPENERS:
                depth += 1
            elif t.text in CLOSERS:
                depth -= 1
                if depth == 0:
                    return j
    raise ValueError("unclosed " + tokens[i].text)


def compound(tokens, i):
    """The Group for the compound command starting at tokens[i], and the index after it."""
    end = block_end(tokens, i)
    kw, inner = tokens[i].text, tokens[i + 1 : end]
    if kw == "case":
        items = []
        case_bodies(tokens[i : end + 1], 0, items)
        return Group(items), end + 1
    if kw in ("for", "select"):
        d = next((j for j, t in enumerate(inner) if is_word(t, "do") and at_start(inner, j)), None)
        if d is None:
            raise ValueError(kw + " without do")
        head = [t for t in inner[:d] if isinstance(t, Word)]
        return Group(commands(inner[d + 1 :]), head), end + 1
    return Group(commands(inner)), end + 1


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
        fresh = cur is None or isinstance(cur, Simple) and not cur.words and not cur.redirs
        if isinstance(t, Op):
            if t.op in ("|", "|&"):
                close_cmd()
            elif t.op == "(" and i + 1 < len(tokens) and isinstance(tokens[i + 1], Op) and tokens[i + 1].op == ")":
                if not (isinstance(cur, Simple) and len(cur.words) == 1 and not cur.redirs):
                    raise ValueError("() after more than a name")
                cur = None  # NAME() { body }: the body's commands are read as they come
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
        elif isinstance(cur, Group):
            raise ValueError("a word after a group")
        elif fresh and t.text in RESERVED:
            if t.text == "time" and i + 1 < len(tokens) and is_word(tokens[i + 1], "-p"):
                i += 1
        elif fresh and t.text == "function":
            i += 2  # function NAME, then maybe ( ), then the body
            if i + 1 < len(tokens) and isinstance(tokens[i], Op) and tokens[i].op == "(":
                i += 2
            continue
        elif fresh and t.text in OPENERS:
            close_cmd()
            cur, i = compound(tokens, i)
            continue
        elif fresh and t.text in CLOSERS:
            raise ValueError("unmatched " + t.text)
        else:
            if cur is None:
                cur = Simple()
            cur.words.append(t)
        i += 1
    close_pipe()
    return pipelines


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


def redirect_sink(redirs, fd, sink, out=None):
    """Where file descriptor fd ("1" or "2") goes after the command's own redirections, given where it would go
    without them; out is where stdout goes, for 2>&1."""
    for r in redirs:
        if r.op[0] == "<":
            continue
        if r.op in ("&>", "&>>"):
            sink = "tty" if isinstance(r.target, Word) and r.target.text in TTYS else "file"
            continue
        if r.fd != fd:
            continue
        if r.op == ">&":
            if r.target == "-":
                sink = "file"
            elif r.target == "1":
                sink = out or sink
            elif r.target == "2":
                sink = "tty"  # stderr is shown in the session too
            continue
        target = r.target.text if isinstance(r.target, Word) else str(r.target)
        sink = "tty" if target in TTYS else "file"
    return sink


TTYS = ("/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/fd/1", "/dev/fd/2")


def out_sink(redirs, sink):
    return redirect_sink(redirs, "1", sink)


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
    """(reason, on stderr) for a gcloud command, or (None, False)."""
    reason = gcloud_out(argv)
    if reason:
        return reason, False
    path = [w for w in argv[1:4] if not w.startswith("-")]
    if "--log-http" in argv and set(path) & {"run", "functions", "app", "apphosting", "firebase", "secrets"}:
        return "--log-http prints every HTTP response in full, env and secret values included", True
    return None, False


def gcloud_out(argv):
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
    if path[:2] in (["auth", "print-access-token"], ["auth", "print-identity-token"]):
        return "`gcloud %s` prints a live token" % " ".join(path[:2])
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
    m = re.match(r"\s*([a-z-]*)\s*(?:\[[^\]]*\])?\s*(?:\((.*)\))?", fmt, re.S)  # name[attributes](fields)
    name, fields = m.group(1).lower(), m.group(2)
    if name == "none":
        return None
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
    """(reason, writes_a_file, on stderr) for curl, wget, http and xh."""
    b = base(argv[0])
    verbose = {"-v", "--verbose", "--trace", "--trace-ascii"} & set(argv[1:]) or any(
        re.fullmatch(r"-[a-zA-Z]*v[a-zA-Z]*", w) for w in argv[1:]
    )
    if b == "curl" and verbose and any(re.search(r"authorization:|bearer ", w, re.I) for w in argv[1:]):
        return "curl -v prints the request's Authorization header", False, True
    reasons = [r for r in (url_reason(w) for w in argv[1:]) if r]
    if not reasons:
        return None, False, False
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
            to_file = val not in ("-",) + TTYS
    return reasons[0], to_file, False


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
    if path[:3] == ["configure", "get", "token"]:
        return "`doppler configure get token` prints the CLI's token"
    if path[:3] == ["configs", "tokens", "create"] and "--plain" in argv:
        return "`doppler configs tokens create --plain` prints a new service token"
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


def firebase_reason(argv):
    for w in argv[1:]:
        if re.fullmatch(r"(apphosting|functions):secrets:(access|get)|functions:config:get", w):
            return "`firebase %s` prints secret values" % w
    return None


def shell_reason(argv):
    b = base(argv[0])
    if b == "printenv":
        return "`printenv` prints environment values"
    if b == "export" and all(w in ("-p",) for w in argv[1:]):
        return "`export` with no names prints the environment"
    if b in ("declare", "typeset") and any(re.fullmatch(r"-[a-zA-Z]*p[a-zA-Z]*", w) for w in argv[1:]):
        return "`%s -p` prints variables and their values" % b
    if b in ("declare", "typeset") and argv[1:] and all(re.fullmatch(r"-[a-zA-Z]*x[a-zA-Z]*", w) for w in argv[1:]):
        return "`%s %s` prints exported variables and their values" % (b, " ".join(argv[1:]))
    if b == "ps" and any(not w.startswith("-") and re.fullmatch(r"[a-zA-Z]*e[a-zA-Z]*", w) for w in argv[1:]):
        return "`ps e` prints each process's environment"
    if b in ("declare", "typeset") and not argv[1:]:
        return "`%s` with no names prints every variable" % b
    if b == "set" and len(argv) == 1:
        return "`set` with no arguments prints every variable"
    if any(re.fullmatch(r"/proc/[^/]+/environ", w) for w in argv[1:]):
        return "a process's environ file holds its environment values"
    return None


REDUCERS = {"wc", "sha1sum", "sha224sum", "sha256sum", "sha384sum", "sha512sum", "md5sum", "b2sum", "cksum"}
# Commands that show what they are given: a captured dump named in one of these is printed. Other commands (curl -H
# "Authorization: Bearer $t", [ -n "$J" ]) use a captured value without showing it.
PRINTERS = {"echo", "printf", "cat", "tee", "jq", "yq", "python", "python3", "node", "bun", "deno", "ruby", "perl"}
PRINTERS |= {"sed", "awk", "gawk", "grep", "egrep", "head", "tail", "cut", "tr", "sort", "uniq", "column", "fold"}
PRINTERS |= {"xxd", "od", "hexdump", "base64", "strings", "less", "more", "fmt", "paste", "nl", "rev", "printenv"}
PRINTERS |= {"diff", "sdiff", "comm", "join", "cmp", "dd"}


def is_helper(cmd):
    """True when cmd reads its input and prints names, a count or a digest only, never the input itself."""
    if not isinstance(cmd, Simple):
        return False
    a = [w.text for w in cmd.words]
    while a and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", a[0]):
        a.pop(0)
    if a and base(a[0]) == "timeout":  # timeout [options] DURATION COMMAND
        a.pop(0)
        while a and a[0].startswith("-"):
            a.pop(0)
        a = a[1:]
    if not a:
        return False
    b = base(a[0])
    if b == HELPER or a[:3] in (["python3", "-m", "fleet.env_names"], ["python", "-m", "fleet.env_names"]):
        return True
    if b in REDUCERS:
        return True
    if b not in ("grep", "egrep", "fgrep"):
        return False
    for w in a[1:]:
        if w in ("--quiet", "--silent", "--count"):
            return True
        if w.startswith("-") and not w.startswith("--"):
            letters = re.split(r"[efmABCD]", w[1:], maxsplit=1)[0]  # letters after -e, -f, -m... are a value
            if set(letters) & set("qc"):
                return True
    return False


class State:
    def __init__(self):
        self.found = []
        self.dumps = {}  # variable name -> what was captured in it


def check(script, sink, st, depth=0):
    if depth > 8:
        raise ValueError("nested too deep")
    for pipe in commands(Reader(script).tokens()):
        check_pipeline(pipe, sink, st, depth)


def check_pipeline(pipe, sink, st, depth):
    """Data flows down a pipeline: a stage's output reaches the helper when the next stage is the helper, and
    otherwise wherever the next stage's own output goes (jq, python, tee and grep pass what they read on)."""
    sinks = [None] * len(pipe)
    for k in range(len(pipe) - 1, -1, -1):
        if k == len(pipe) - 1:
            natural = sink
        elif is_helper(pipe[k + 1]):
            natural = "helper"
        else:
            natural = sinks[k + 1]
        sinks[k] = out_sink(pipe[k].redirs, natural)
    for cmd, out in zip(pipe, sinks, strict=True):
        if isinstance(cmd, Group):
            for w in cmd.head:
                for _kind, script in w.subs:
                    check(script, "tty", st, depth + 1)  # a for list is printed if the loop prints it
            for inner in cmd.items:
                check_pipeline(inner, out, st, depth)
        else:
            check_simple(cmd, out, st, depth)


def dumped(script, depth):
    """What the script would print if its output reached the session, or None."""
    scratch = State()
    check(script, "tty", scratch, depth + 1)
    return scratch.found[0].split(", and its output")[0] if scratch.found else None


def refs(word, names):
    return [n for n in names if re.search(r"\$\{?%s\b" % re.escape(n), word.bare)]


def check_simple(cmd, out, st, depth):
    helper = is_helper(cmd)
    words = [w.text for w in cmd.words]
    argv, inner, reason = core(words)
    # A substitution in an argument or a redirection is printed only by a command that shows what it is given
    # (echo "$(printenv X)", diff <(...) <(...)); curl -H "Authorization: Bearer $(gcloud auth print-access-token)"
    # uses it. A wrapper's inner script (bash -c) is read below with the command's own output.
    shows = inner is not None or not argv or base(argv[0]) in PRINTERS
    arg_sink = "helper" if helper else (out if shows else "capture")
    for w in cmd.words:
        for kind, script in w.subs:
            if kind == "cmd" and w.whole_sub:
                what = dumped(script, depth)
                check(script, "capture", st, depth + 1)
                name = w.text.split("=", 1)[0].lstrip("+")
                if what:
                    st.dumps[name] = what
                else:
                    st.dumps.pop(name, None)
            else:
                check(script, arg_sink, st, depth + 1)
    for r in cmd.redirs:
        if isinstance(r.target, Word):
            for _kind, script in r.target.subs:
                check(script, "helper" if helper and r.op == "<" else arg_sink, st, depth + 1)
    err = redirect_sink(cmd.redirs, "2", "tty", out)
    if inner is not None:
        check(inner, out, st, depth + 1)
        return
    if argv and not helper and base(argv[0]) in PRINTERS:
        used = [
            n
            for w in cmd.words + [r.target for r in cmd.redirs if isinstance(r.target, Word)]
            for n in refs(w, st.dumps)
        ]
        for n in dict.fromkeys(used):
            if out not in SAFE_SINKS:
                st.found.append("$%s holds the output of a dump (%s), and this reaches the session" % (n, st.dumps[n]))
    for r in cmd.redirs:
        if r.op in ("<", "<>") and isinstance(r.target, Word) and re.fullmatch(r"/proc/[^/]+/environ", r.target.text):
            reason = reason or "a process's environ file holds its environment values"
    if reason is None and argv and not {"--help", "-h", "help"} & set(argv[1:]):
        b = base(argv[0])
        if b == "gcloud":
            reason, on_err = gcloud_reason(argv)
            if on_err:
                out = err
        elif b in ("curl", "wget", "http", "https", "xh"):
            reason, to_file, on_err = http_reason(argv)
            if on_err:
                out = err
            elif to_file:
                out = "file"
        elif b == "doppler":
            reason = doppler_reason(argv)
        elif b == "firebase":
            reason = firebase_reason(argv)
        else:
            reason = shell_reason(argv)
    if reason and out not in SAFE_SINKS:
        st.found.append("%s, and its output reaches the session" % reason)


COARSE = re.compile(
    r"\bprintenv\b|doppler\s+secrets|gcloud\s+(?:alpha\s+|beta\s+)?(?:run|functions|app)\s+\S+\s+describe|"
    r"secrets\s+versions\s+access|/proc/\S*/environ|firebaseapphosting\.googleapis|run\.googleapis|secrets:access"
)


def refusals(command):
    """Why the command would print env or secret values into the session, or [] when it would not. A command the
    reader cannot follow is refused only when it mentions such a source (and not the helper); otherwise it passes,
    said on stderr."""
    st = State()
    try:
        check(command, "tty", st)
    except (ValueError, IndexError, RecursionError) as e:
        m = COARSE.search(command)
        if m and HELPER not in command:
            return [
                "the guard could not follow this command (%s) and it uses %r, which can print values; split it into "
                "simpler commands" % (e, m.group())
            ]
        print("fleet-lane-guard: command not read (%s); passed" % e, file=sys.stderr)
        return []
    return list(dict.fromkeys(st.found))
