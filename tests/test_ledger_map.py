import hashlib
import html
import http.client
import inspect
import os
import re
import threading

import pytest
from conftest import run

from fleet import config, ledger_map
from fleet.store import Local, ReadOnly


class Spy:
    def __init__(self, inner):
        self.inner, self.calls = inner, []

    def __getattr__(self, k):
        self.calls.append(k)
        return getattr(self.inner, k)


def tree_hash(root):
    h = hashlib.sha256()
    for d, _, files in sorted(os.walk(root)):
        for f in sorted(files):
            h.update(f.encode() + open(os.path.join(d, f), "rb").read())
    return h.hexdigest()


@pytest.fixture
def served(env):
    run(env, "ledger", "request", "site", "--name", "<script>alert(1)</script>", "--words", "w")
    run(env, "ledger", "place", "web", "--name", "Web", "--request", "site", "--item", "A|b")
    cfg = config.load()
    spy = Spy(Local(cfg["store"]["path"], cfg["store"]["prefix"]))
    srv = ledger_map.serve(ledger_map.Map(ReadOnly(spy)), "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], spy, cfg["store"]["path"]
    srv.shutdown()


def req(port, method, path="/", body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, path, body=body)
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def test_reads_only_and_refuses_writes(served):
    port, spy, root = served
    before = tree_hash(root)
    s, h, b = req(port, "GET", "/")
    assert s == 200 and b"Lane Map" in b
    assert "script-src 'sha256-" in h["Content-Security-Policy"] and h["X-Frame-Options"] == "DENY"
    assert b"<script>alert(1)" not in b and b"&lt;script&gt;alert(1)" in b
    assert req(port, "GET", "/state")[0] == 200 and req(port, "GET", "/frag")[0] == 200
    assert req(port, "HEAD", "/")[0] == 200
    assert req(port, "GET", "/../etc/passwd")[0] == 404
    for m in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "PROPFIND", "MKCOL", "FOO"):
        s, h, _ = req(port, m, "/state", body=b'{"state":"cleared"}')
        assert s == 405 and h["Allow"] == "GET, HEAD", m
    assert tree_hash(root) == before
    assert set(spy.calls) <= {"read", "list"} and spy.calls


def test_map_has_no_write_path():
    ro = ReadOnly(Local.__new__(Local))
    assert not hasattr(ro, "write")
    src = inspect.getsource(ledger_map)
    for bad in (".write(", "update(", "upload", "delete", "compose", "rewrite"):
        assert bad not in src.replace("self.wfile.write(", "").replace("self.cache.update(", ""), bad
    assert "readonly=True" in src


def test_default_bind_is_loopback(env):
    assert config.load()["map"]["bind"] == "127.0.0.1"


def test_readonly_open_creates_nothing(tmp_path, monkeypatch):
    cfg = tmp_path / "fleet.toml"
    cfg.write_text('[store]\nbackend = "local"\npath = "%s"\n' % (tmp_path / "nostore"))
    monkeypatch.setenv("FLEET_CONFIG", str(cfg))
    from fleet.store import open_store

    st = open_store(config.load(), readonly=True)
    assert not hasattr(st, "write") and st.list("lanes/") == []
    assert not (tmp_path / "nostore").exists()


def test_exposed_bind_needs_a_token(served):
    port, spy, root = served
    m = ledger_map.Map(ReadOnly(spy))
    with pytest.raises(SystemExit) as e:
        ledger_map.serve(m, "0.0.0.0", 0)
    assert "map.token" in str(e.value)
    srv = ledger_map.serve(m, "127.0.0.1", 0, token="s3cret")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    p = srv.server_address[1]
    try:
        assert req(p, "GET", "/state")[0] == 401
        assert req(p, "GET", "/state?token=wrong")[0] == 401
        assert req(p, "GET", "/state?token=s3cret")[0] == 200
        c = http.client.HTTPConnection("127.0.0.1", p, timeout=5)
        c.request("GET", "/frag", headers={"Authorization": "Bearer s3cret"})
        assert c.getresponse().status == 200
        assert req(p, "POST", "/state")[0] == 401
        assert req(p, "PROPFIND", "/state")[0] == 401
        assert req(p, "POST", "/state?token=s3cret")[0] == 405
    finally:
        srv.shutdown()


def test_local_store_refuses_symlinks(tmp_path):
    secret = tmp_path / "secret.json"
    secret.write_text('{"password": "x"}')
    st = Local(str(tmp_path / "store"), "ledger/")
    os.makedirs(tmp_path / "store" / "ledger" / "lanes")
    os.symlink(secret, tmp_path / "store" / "ledger" / "lanes" / "evil.json")
    os.symlink(tmp_path, tmp_path / "store" / "ledger" / "requests")
    assert st.list("lanes/") == [] and st.list("lanes/", children=False) == []
    for name in ("lanes/evil.json", "requests/secret.json"):
        with pytest.raises(ValueError):
            st.read(name)


def test_store_prefix_link_is_refused_and_root_link_is_resolved(tmp_path):
    real = tmp_path / "real"
    (real / "ledger" / "lanes").mkdir(parents=True)
    (real / "ledger" / "lanes" / "a.json").write_text('{"slug": "a"}')
    os.symlink(real, tmp_path / "chosen")
    st = Local(str(tmp_path / "chosen"), "ledger/")
    assert st.root.startswith(str(real)) and st.read("lanes/a.json")[0] == {"slug": "a"}
    outside = tmp_path / "outside"
    (outside / "lanes").mkdir(parents=True)
    (outside / "lanes" / "b.json").write_text("{}")
    (tmp_path / "s2").mkdir()
    os.symlink(outside, tmp_path / "s2" / "ledger")
    st2 = Local(str(tmp_path / "s2"), "ledger/", create=False)
    with pytest.raises(ValueError):
        st2.read("lanes/b.json")


def test_link_inside_a_multi_level_prefix_is_refused(tmp_path):
    outside = tmp_path / "outside" / "ledger" / "lanes"
    outside.mkdir(parents=True)
    (outside / "b.json").write_text("{}")
    (tmp_path / "store").mkdir()
    os.symlink(tmp_path / "outside", tmp_path / "store" / "alias")
    st = Local(str(tmp_path / "store"), "alias/ledger/", create=False)
    with pytest.raises(ValueError):
        st.read("lanes/b.json")
    with pytest.raises(ValueError):
        st.list("lanes/")


def test_list_of_the_store_root_refuses_a_linked_prefix(tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.json").write_text("{}")
    (tmp_path / "store").mkdir()
    os.symlink(tmp_path / "outside", tmp_path / "store" / "ledger")
    st = Local(str(tmp_path / "store"), "ledger/", create=False)
    with pytest.raises(ValueError):
        st.list("")


def test_map_remembers_its_token_in_a_cookie(served):
    port, spy, root = served
    m = ledger_map.Map(ReadOnly(spy))
    srv = ledger_map.serve(m, "127.0.0.1", 0, token="s3cret")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    p = srv.server_address[1]

    def get(path, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", p, timeout=5)
        c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        r = c.getresponse()
        r.read()
        return r.status, r.getheader("Set-Cookie") or ""

    try:
        code, sc = get("/?token=s3cret")
        assert code == 200 and "fleet_map_token=s3cret" in sc
        assert "HttpOnly" in sc and "SameSite=Strict" in sc and "Path=/" in sc
        jar = sc.split(";")[0]
        assert get("/", jar) == (200, ""), "the plain address works with the cookie, and no cookie is set again"
        assert get("/frag", jar)[0] == 200
        assert get("/")[0] == 401, "no token and no cookie"
        assert get("/", "fleet_map_token=wrong")[0] == 401
        code, sc = get("/?token=wrong")
        assert code == 401 and sc == "", "a wrong token sets no cookie"
        assert get("/", "fleet_map_token=s3cret; other=1")[0] == 200
        assert get("/", 'garbage="')[0] == 401
    finally:
        srv.shutdown()


@pytest.fixture
def cleared_map(env):
    run(env, "ledger", "request", "old", "--name", "Old work", "--words", "w")
    run(env, "ledger", "place", "gone-lane", "--name", "Gone", "--request", "old", "--item", "A|b")
    run(env, "ledger", "set", "gone-lane", "--state", "cleared")
    run(env, "ledger", "request", "mix", "--name", "Mixed work", "--words", "w")
    run(env, "ledger", "place", "live-lane", "--name", "Live", "--request", "mix", "--item", "C|d")
    run(env, "ledger", "place", "done-lane", "--name", "Done", "--request", "mix", "--item", "E|f")
    run(env, "ledger", "set", "done-lane", "--state", "cleared")
    run(env, "ledger", "request", "empty", "--name", "Empty work", "--words", "w")
    cfg = config.load()
    return ledger_map.Map(ReadOnly(Local(cfg["store"]["path"], cfg["store"]["prefix"])), ttl=0)


def stat(page, label):
    return re.search(r"<b>([^<]*)</b><span>%s</span>" % label, page).group(1)


def test_cleared_lanes_are_hidden_by_default(cleared_map):
    page = cleared_map.page()
    assert "data-s='gone-lane'" not in page and "data-s='done-lane'" not in page, "a cleared lane rendered by default"
    assert "Old work" not in page, "a request whose lanes are all cleared is hidden"
    assert "data-s='live-lane'" in page and "Mixed work" in page and "Empty work" in page
    assert (stat(page, "Requests"), stat(page, "Items Done")) == ("2", "0/1")
    assert "show cleared (2)" in page
    shown = cleared_map.page(show_cleared=True)
    for s in ("gone-lane", "done-lane", "live-lane"):
        assert "data-s='%s'" % s in shown
    assert "Old work" in shown and "hide cleared (2)" in shown
    assert (stat(shown, "Requests"), stat(shown, "Items Done")) == ("3", "0/3")


def test_cleared_toggle_keeps_the_token(cleared_map):
    srv = ledger_map.serve(cleared_map, "127.0.0.1", 0, token="s3cret")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    p = srv.server_address[1]

    def follow(path):
        s, _, b = req(p, "GET", path)
        assert s == 200, path
        b = b.decode()
        return b, html.unescape(re.search(r"<a class=tog href='([^']*)'", b).group(1))

    try:
        page, href = follow("/?token=s3cret")
        assert "data-s='gone-lane'" not in page and "token=s3cret" in href and "cleared=1" in href
        shown, back = follow(href)
        assert "data-s='gone-lane'" in shown, "the toggle reveals cleared lanes"
        assert "token=s3cret" in back and "cleared" not in back
        assert "data-s='gone-lane'" not in follow(back)[0]
        frag = req(p, "GET", "/frag" + href[1:])[2].decode()
        assert "data-s='gone-lane'" in frag, "the 10 s refresh keeps the cleared view"
    finally:
        srv.shutdown()


def test_cleared_toggle_escapes_the_query(cleared_map):
    page = cleared_map.page(token="'><script>x</script>")
    assert "<script>x" not in page and "%27%3E%3Cscript%3E" in page
