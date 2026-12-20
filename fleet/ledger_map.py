"""fleet-ledger-map [--port N] [--bind ADDR]: the lane map, a read-only web page of requests, their lanes, lane state and items.

Read-only by construction: the map gets a store wrapper with no write method (and can use its own read-only
credentials, map.credentials), serves GET and HEAD on three paths only, answers every other method with 405,
never echoes errors, and sends a strict Content-Security-Policy. It binds map.bind (default 127.0.0.1) and refuses
any other bind unless map.token is set; then every request, whatever its method, needs "Authorization: Bearer <token>"
or ?token=<token>; a visit with a right ?token= sets an HttpOnly, SameSite=Strict cookie holding it, so the plain
address works afterwards. The map speaks plain HTTP: off loopback, put it behind a TLS proxy so the token is not sent in clear.

Each lane row shows its machine, its model and effort (as its live session was started, else as placed) and its role.
Cleared lanes are hidden by default, and so is a request whose lanes are all cleared; the "show cleared (n)" link
(?cleared=1, keeping ?token=) brings them back, and the counts at the top always match the lanes on the page."""

import argparse
import base64
import calendar
import hashlib
import hmac
import html
import http.cookies
import json
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config
from .store import NotFound, open_store

STATES = ("queued", "running", "idle", "cleared")
ITEM_STATES = ("todo", "doing", "done", "blocked")
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1b2027;--mut:#6b7684;--line:#e4e8ee;--soft:#eef1f5;--run:#2f9e63;--que:#c08a14;--idle:#6b7684;--clr:#98a2af;--bad:#d4493f;--acc:#4a6cf7;--bar:#a0826a}
@media (prefers-color-scheme:dark){:root{--bg:#101317;--card:#181c22;--fg:#e8ebef;--mut:#93a0ae;--line:#262c35;--soft:#1f242c;--run:#5ccf91;--que:#e3b341;--idle:#93a0ae;--clr:#6b7683;--bad:#f97066;--acc:#8aa2ff;--bar:#cdb09a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,sans-serif;-webkit-font-smoothing:antialiased}main{max-width:980px;margin:0 auto;padding:28px 16px 48px}
header{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap;margin-bottom:20px}h1{font-size:26px;letter-spacing:-.02em;margin:0}.sub{color:var(--mut);margin:2px 0 0;font-size:14px}
.stats{display:flex;gap:10px;flex-wrap:wrap}.stat{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:8px 14px;min-width:92px}.stat b{display:block;font-size:22px;line-height:1.2}.stat span{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.05em}
.req{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px 18px 8px;margin-bottom:18px;box-shadow:0 1px 3px rgba(20,30,50,.06),0 10px 28px -14px rgba(20,30,50,.14)}
.req h2{font-size:18px;margin:0;letter-spacing:-.01em}.words{color:var(--mut);margin:2px 0 14px;font-size:14px}
.lane{border-top:1px solid var(--line);padding:2px 0}.lane:first-of-type{border-top:0}.lane.cleared{opacity:.55}.top{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.name{font-weight:600}
summary{list-style:none;cursor:pointer;padding:12px 10px;margin:0 -10px;border-radius:12px;transition:background .15s}summary:hover{background:var(--soft)}summary::-webkit-details-marker{display:none}.caret{display:inline-block;width:12px;color:var(--mut);font-size:12px;transition:transform .15s}.caret::before{content:"\\25b8"}details[open]>summary .caret{transform:rotate(90deg)}summary:hover .name{color:var(--acc)}summary:focus-visible{outline:2px solid var(--acc);outline-offset:4px;border-radius:8px}.lane>ul{padding-top:8px}
@media (prefers-reduced-motion:reduce){summary,.caret{transition:none}}
.chip{display:inline-flex;align-items:center;gap:6px;padding:2px 10px;border-radius:99px;background:var(--soft);font-size:12px;font-weight:600;color:var(--c)}.chip i{width:7px;height:7px;border-radius:50%;background:var(--c)}.running{--c:var(--run)}.running i{animation:p 1.6s ease-in-out infinite}.queued{--c:var(--que)}.idle{--c:var(--idle)}.cleared{--c:var(--clr)}.blocked{--c:var(--bad)}
@keyframes p{50%{opacity:.25}}@media (prefers-reduced-motion:reduce){.running i{animation:none}}
.when{margin-left:auto;color:var(--mut);font-size:13px}.bar{height:6px;border-radius:99px;background:var(--soft);margin:10px 0 8px;overflow:hidden}.bar div{height:100%;background:var(--bar);border-radius:99px}
ul{list-style:none;margin:0;padding:0}li{display:grid;grid-template-columns:20px 1fr;gap:2px 6px;padding:5px 0}li .g{color:var(--mut)}li.done .g{color:var(--run)}li.doing .g{color:var(--acc)}li.blocked .g,li.blocked .t{color:var(--bad)}li .v{grid-column:2;color:var(--mut);font-size:13px}
.tog{display:inline-block;margin:-8px 0 16px;padding:4px 10px;border-radius:8px;color:var(--mut);font-size:13px;text-decoration:none;cursor:pointer;transition:background .15s,color .15s}.tog:hover{background:var(--soft);color:var(--acc)}.tog:active{background:var(--line)}.tog:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
@media (prefers-reduced-motion:reduce){.tog{transition:none}}
"""


class Map:
    def __init__(self, store, ttl=3):
        self.st, self.ttl = store, ttl
        self.cache, self.lock = {"t": 0, "d": None}, threading.Lock()

    def read(self):
        with self.lock:
            if time.time() - self.cache["t"] < self.ttl and self.cache["d"]:
                return self.cache["d"]
            d = {}
            for p in ("requests", "lanes"):
                d[p] = []
                for name in self.st.list(p + "/"):
                    if name.endswith(".json"):
                        try:
                            d[p].append(self.st.read(name)[0])
                        except NotFound:
                            pass
            self.cache.update(t=time.time(), d=d)
            return d

    def page(self, show_cleared=False, token=""):
        d = self.read()
        lanes = {ln.get("slug"): ln for ln in d["lanes"]}
        out = []
        n_req = n_run = n_it = n_dn = n_clr = 0
        for r in sorted(d["requests"], key=lambda r: r.get("created", ""), reverse=True):
            rows = []
            found = [(s, lanes[s]) for s in r.get("lanes", []) if s in lanes]
            states = [cls(ln.get("state"), STATES, "queued") for _, ln in found]
            n_clr += states.count("cleared")
            if not show_cleared and found and all(st == "cleared" for st in states):
                continue  # every lane of this request is cleared: the request goes with them
            n_req += 1
            for (s, ln), st in zip(found, states, strict=True):
                if st == "cleared" and not show_cleared:
                    continue
                items = ln.get("items", [])
                done = sum(1 for i in items if i.get("status") == "done")
                n_run += st == "running"
                n_it += len(items)
                n_dn += done
                pct = int(100 * done / len(items)) if items else 0
                li = "".join(
                    "<li class='%s'><span class=g>%s</span><span class=t>%s</span>%s</li>"
                    % (
                        cls(i.get("status"), ITEM_STATES, "todo"),
                        GL[cls(i.get("status"), ITEM_STATES, "todo")],
                        esc(i.get("title")),
                        "<span class=v>%s</span>" % esc(str(i.get("verdict"))[:200]) if i.get("verdict") else "",
                    )
                    for i in items
                )
                rows.append(
                    "<details class='lane %s' data-s='%s'><summary><div class=top><span class=caret></span><span class=name>%s</span>"
                    "<span class='chip %s'><i></i>%s</span><span class=when>%s%d of %d done · %s</span></div>"
                    "<div class=bar><div style='width:%d%%'></div></div></summary><ul>%s</ul></details>"
                    % (
                        st,
                        esc(s),
                        esc(ln.get("name", s)),
                        st,
                        st.title(),
                        ("on %s · " % esc(ln["host"]) if ln.get("host") else "") + agent(ln),
                        done,
                        len(items),
                        esc(ago(ln.get("last_active", "")) or fmt(ln.get("last_active", ""))),
                        pct,
                        li,
                    )
                )
            out.append(
                "<section class=req><h2>%s</h2><p class=words>%s</p>%s</section>"
                % (
                    esc(r.get("name")),
                    esc(str(r.get("words", ""))[:300]),
                    "".join(rows) or "<p class=words>No lanes yet</p>",
                )
            )
        stats = "".join(
            "<div class=stat><b>%s</b><span>%s</span></div>" % x
            for x in ((n_req, "Requests"), (n_run, "Running"), ("%d/%d" % (n_dn, n_it), "Items Done"))
        )
        tog = ""
        if n_clr:
            q = urllib.parse.urlencode(
                ([("cleared", "1")] if not show_cleared else []) + ([("token", token)] if token else [])
            )
            tog = "<a class=tog href='%s'>%s cleared (%d)</a>" % (
                esc("/?" + q if q else "/"),
                "hide" if show_cleared else "show",
                n_clr,
            )
        empty = "<p class=sub>No requests yet</p>" if not n_clr or show_cleared else ""
        return (
            "<header><div><h1>Lane Map</h1><p class=sub>Every request and the lanes working it, live from the ledger</p></div>"
            "<div class=stats>%s</div></header>%s%s" % (stats, tog, "".join(out) or empty)
        )

    def full(self, show_cleared=False, token=""):
        return (
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Lane Map</title><style>%s</style><main id=app>%s</main><script>%s</script>"
            % (CSS, self.page(show_cleared, token), JS)
        )


def agent(ln):
    """The lane's model and effort as the map shows them: while its session is up (running or idle), what that
    session was started with (nothing when that is not known); otherwise what the lane is placed with. Its role beside them. '' when there is none."""
    ran = ln.get("launched") if isinstance(ln.get("launched"), dict) else {}  # none: started before it was kept
    src = ran if ln.get("state") in ("running", "idle") else ln
    model, effort = (src.get(k) or "" for k in ("model", "effort"))
    bits = [str(model)] if model else []
    if effort:
        bits.append("%s effort" % effort)
    if ln.get("role"):
        bits.append("role %s" % ln["role"])
    return "".join("%s · " % esc(b) for b in bits)


def esc(v):
    return html.escape("" if v is None else str(v), quote=True)


def cls(v, allowed, default):
    return v if v in allowed else default


def fmt(t):
    try:
        return time.strftime("%d %b %H:%M", time.strptime(t, "%Y%m%dT%H%M%SZ"))
    except (TypeError, ValueError):
        return ""


def ago(t):
    try:
        s = max(0, int(time.time() - calendar.timegm(time.strptime(t, "%Y%m%dT%H%M%SZ"))))
    except (TypeError, ValueError):
        return ""
    return (
        "just now"
        if s < 60
        else "%d min ago" % (s // 60)
        if s < 3600
        else "%d h ago" % (s // 3600)
        if s < 172800
        else "%d days ago" % (s // 86400)
    )


GL = {"done": "●", "doing": "◐", "blocked": "⚠", "todo": "○"}
JS = (
    "(function(){var a=document.getElementById('app');"
    "function keep(){var o={};a.querySelectorAll('details[open]').forEach(function(d){o[d.dataset.s]=1});return o}"
    "function go(){if(document.hidden)return;"
    "fetch('/frag'+location.search,{cache:'no-store'}).then(function(r){return r.ok?r.text():null}).then(function(h){if(!h)return;"
    "if(h===a.innerHTML.replace(/ open=\"\"/g,''))return;var o=keep();a.innerHTML=h;"
    "a.querySelectorAll('details').forEach(function(d){if(o[d.dataset.s])d.open=true})}).catch(function(){})}"
    "setInterval(go,10000);document.addEventListener('visibilitychange',function(){if(!document.hidden)go()})})()"
)
CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-%s'; connect-src 'self'; img-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    % base64.b64encode(hashlib.sha256(JS.encode()).digest()).decode()
)
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def handler(m, token=""):
    class H(BaseHTTPRequestHandler):
        server_version = "fleet-ledger-map"
        sys_version = ""

        set_cookie = False

        def _send(self, code, body, ct, extra=None, head=False):
            self.send_response(code)
            for k, v in {**HEADERS, **(extra or {})}.items():
                self.send_header(k, v)
            if self.set_cookie and code == 200:
                self.send_header(
                    "Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000" % (COOKIE, token)
                )
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _authorized(self, head=False):
            self.set_cookie = False
            query = self.path.partition("?")[2]
            cookies = http.cookies.SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
            except http.cookies.CookieError:
                pass
            jar = cookies[COOKIE].value if COOKIE in cookies else ""
            if (
                not token
                or hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token)
                or hmac.compare_digest(jar, token)
            ):
                return True
            if hmac.compare_digest(dict(urllib.parse.parse_qsl(query)).get("token", ""), token):
                self.set_cookie = True  # one visit with ?token= is remembered, so the plain address works after it
                return True
            self._send(401, b"token required", "text/plain", {"WWW-Authenticate": "Bearer"}, head=head)
            return False

        def _get(self, head):
            if not self._authorized(head):
                return
            path, _, query = self.path.partition("?")
            q = dict(urllib.parse.parse_qsl(query))
            view = (q.get("cleared") == "1", q.get("token", ""))
            try:
                if path == "/state":
                    body, ct = json.dumps(m.read()).encode(), "application/json"
                elif path == "/frag":
                    body, ct = m.page(*view).encode(), "text/html; charset=utf-8"
                elif path == "/":
                    body, ct = m.full(*view).encode(), "text/html; charset=utf-8"
                else:
                    return self._send(404, b"not found", "text/plain", head=head)
            except Exception as e:
                print(
                    time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), "read failed:", repr(e), file=sys.stderr, flush=True
                )
                return self._send(503, b"ledger unavailable", "text/plain", head=head)
            self._send(200, body, ct, head=head)

        def do_GET(self):
            self._get(False)

        def do_HEAD(self):
            self._get(True)

        def _refuse(self):
            if not self._authorized():
                return
            self._send(405, b"read only", "text/plain", {"Allow": "GET, HEAD"})

        def __getattr__(self, name):
            if name.startswith("do_"):
                return self._refuse
            raise AttributeError(name)

        def log_message(self, *a):
            pass

    return H


LOOPBACK = ("127.0.0.1", "::1", "localhost")
COOKIE = "fleet_map_token"


def serve(m, bind, port, token=""):
    if bind not in LOOPBACK and not token:
        raise config.ConfigError(
            "map.bind %s is not loopback: set map.token (or FLEET_MAP_TOKEN) to expose the map" % bind
        )
    return ThreadingHTTPServer((bind, port), handler(m, token))


def main(argv=None):
    cfg = config.load()
    ap = argparse.ArgumentParser(
        prog="fleet-ledger-map", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--port", type=int, default=int(cfg["map"]["port"]))
    ap.add_argument("--bind", default=cfg["map"]["bind"])
    g = ap.parse_args(argv)
    store = open_store(cfg, credentials=cfg["map"]["credentials"] or None, readonly=True)
    srv = serve(Map(store), g.bind, g.port, cfg["map"]["token"])
    print("lane map on http://%s:%d" % (g.bind, g.port), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
