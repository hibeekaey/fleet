import os

from conftest import run


def test_fleet_store_lists_and_reads_messages_without_rclone(env):
    assert run(env, "ledger", "say", "hello from the coordinator").returncode == 0
    env = dict(env, PATH="/usr/bin:/bin")  # no rclone anywhere
    r = run(env, "store_cli", "ls", "ledger/messages")
    assert r.returncode == 0, r.stderr
    names = r.stdout.split()
    assert len(names) == 1 and names[0].endswith(".json"), "fleet-store cannot list ledger/messages"
    assert run(env, "store_cli", "ls", "ledger").stdout.split().count("messages/") == 1
    assert names[0] in run(env, "store_cli", "ls", "~/fleet/ledger", "-R", "--include", "*.json").stdout
    c = run(env, "store_cli", "cat", "ledger/messages/" + names[0])
    assert c.returncode == 0 and "hello from the coordinator" in c.stdout
    g = run(env, "store_cli", "grep", "ledger", "--", "-l", "hello from")
    assert g.returncode == 0 and g.stdout.strip() == os.path.join(env["HOME"], "fleet", "ledger", "messages", names[0])
    assert run(env, "store_cli", "cat", "ledger/../../etc/passwd").returncode != 0
    assert run(env, "store_cli", "frob", "x").returncode == 2
