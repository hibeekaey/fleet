import os
import re

import pytest
from conftest import SRC

from fleet import config


def test_missing_bucket_is_a_clear_error(tmp_path, monkeypatch):
    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nprefix = 'x/'\n")
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    monkeypatch.delenv("FLEET_BUCKET", raising=False)
    with pytest.raises(SystemExit) as e:
        config.load()
    assert "store.bucket is not set" in str(e.value)


def test_unknown_key_is_refused(tmp_path, monkeypatch):
    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nbucket = 'b'\nbukket = 'typo'\n")
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    with pytest.raises(SystemExit) as e:
        config.load()
    assert "unknown key store.bukket" in str(e.value)


def test_file_then_env(tmp_path, monkeypatch):
    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nbucket = 'example-fleet-bucket'\nprefix = 'l'\n[map]\nport = 5000\n")
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    monkeypatch.setenv("FLEET_MAP_PORT", "6000")
    c = config.load()
    assert c["store"]["bucket"] == "example-fleet-bucket" and c["store"]["prefix"] == "l/" and c["map"]["port"] == 6000
    assert c["map"]["bind"] == "127.0.0.1"


def test_example_config_has_every_key():
    import tomllib

    ex = tomllib.load(open(os.path.join(SRC, "fleet.example.toml"), "rb"))
    text = open(os.path.join(SRC, "fleet.example.toml")).read()
    for sec, keys in config.DEFAULTS.items():
        for k in keys:
            assert k in ex.get(sec, {}) or re.search(r"#\s*%s\s*=" % k, text), (
                "%s.%s missing from fleet.example.toml" % (sec, k)
            )


# Company-specific values: a literal bucket, an email, an owner ruling. Placeholders start with "example".
GENERIC = r"gs://(?!example|\$)[A-Za-z0-9]|\(owner,|[A-Za-z0-9._%+-]+@(?!example)[A-Za-z0-9-]+\.[A-Za-z]{2,}"
EXTRA = [w for w in os.environ.get("FLEET_FORBIDDEN_WORDS", "").split(",") if w.strip()]
OWNER = re.compile("|".join([GENERIC] + [re.escape(w.strip()) for w in EXTRA]), re.I)


def scan(root):
    hits, files_read = [], 0
    for d, _, files in os.walk(root):
        if any(x in d for x in ("__pycache__", ".venv", ".pytest_cache", "/.git")):
            continue
        for f in files:
            if f.endswith(".lock") or f.endswith(".pyc") or os.path.join(d, f) == os.path.abspath(__file__):
                continue
            files_read += 1
            for n, line in enumerate(open(os.path.join(d, f), errors="replace"), 1):
                if OWNER.search(line):
                    hits.append("%s:%d: %s" % (os.path.relpath(os.path.join(d, f), root), n, line.strip()))
    return hits, files_read


def test_no_owner_specific_values():
    hits, files_read = scan(SRC)
    assert files_read > 20, "scanned only %d files" % files_read
    assert not hits, "\n".join(hits)


def test_owner_guard_catches_values(tmp_path):
    (tmp_path / "a.toml").write_text(
        'bucket = "gs://acme-ledger"\nwho = "ops@acme.io"\nnote = "(owner, 1 Jan)"\nok = "gs://$B gs://example-x admin@example.invalid"\n'
    )
    hits, n = scan(str(tmp_path))
    assert n == 1 and len(hits) == 3, hits


def test_empty_lane_home_is_a_clear_error(tmp_path, monkeypatch):
    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nbucket = 'b'\n[lanes]\nhome = ''\n")
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    monkeypatch.delenv("FLEET_LANE_HOME", raising=False)
    with pytest.raises(SystemExit) as e:
        config.load()
    assert "lanes.home is empty" in str(e.value)


def test_local_backend_needs_a_path(tmp_path, monkeypatch):
    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nbackend = 'local'\n")
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    monkeypatch.delenv("FLEET_STORE_PATH", raising=False)
    with pytest.raises(SystemExit) as e:
        config.load()
    assert "store.path is not set" in str(e.value)


@pytest.mark.parametrize("prefix", ["/etc/", "../x/", "a/../../b/"])
def test_prefix_must_stay_inside(tmp_path, monkeypatch, prefix):
    p = tmp_path / "fleet.toml"
    p.write_text("[store]\nbucket = 'b'\nprefix = '%s'\n" % prefix)
    monkeypatch.setenv("FLEET_CONFIG", str(p))
    with pytest.raises(SystemExit) as e:
        config.load()
    assert "store.prefix must be a relative folder" in str(e.value)
