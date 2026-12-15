# fleet

Coordinate long-running AI coding agents across multiple machines using a shared ledger for assignments, communication, progress tracking, and verification results.

People submit requests to a coordinator, which divides the work into lanes in a shared ledger. Each lane is a persistent coding-agent session on a designated machine, with its own working directory. Lanes execute assignments, report progress and verification results, and communicate with the coordinator. A watcher manages their sessions, and a read-only map shows the state of the work. One install script and one config file set up the roles on each machine.

## Architecture

![Fleet architecture: a coordinator and lane map on a work machine, the ledger in an object store, and a watcher with long-running lane sessions on a lane host](docs/images/architecture.png)

| No | From | To | What moves |
| --- | --- | --- | --- |
| 1 | Person | Coordinator | The person asks for work in plain words. |
| 2 | Coordinator | Ledger | The coordinator writes messages, requests, lane items and inbox files under a write condition; its coordinator watch reads lane events back. |
| 3 | Lane map | Ledger | The lane map reads the request and lane objects. |
| 4 | Watcher | Ledger | The watcher reads lanes and inbox files, writes each lane's state and notes a stalled lane. |
| 5 | Watcher | Lane session | The watcher starts and feeds the lane session, prompts it when stalled and ends it after three idle days. |
| 6 | Lane session | Ledger | The lane reads its items and writes their status and verdicts. |
| 7 | One lane | Source control | The lane pulls and pushes its work branch; no code passes through the store. |
| 8 | Coordinator | Source control | The coordinator pulls lane branches for review; releases stay with the person. |
| 9 | Lane session | Subagents and verifier | The lane starts subagents and calls the verifier on its own results. |

The design, its merits and its limits are set out in the white paper, [A Centralized Working Brain for Distributed Agent Work](docs/whitepaper.pdf).

## Install

```sh
cp fleet.example.toml fleet.toml   # set store.bucket and the [install] roles for this machine
make install                       # checks fleet.toml and this machine, then installs
make help                          # every other target: install-check, test, lint, ci, clean-machine
```

Read [docs/ADOPTING.md](docs/ADOPTING.md) for the parts, prerequisites, config, setup across machines, the coordinator hook and a first request.

## Across machines

The fleet is multi-machine: any number of coordinator machines (role `coordinator`, one also `map`) and lane machines (role `lanes`, Linux VMs the package does not create; usually one). Every machine installs this package with its own `fleet.toml`, and all name the same `store.bucket` and `store.prefix`; the usual setup is one coordinator machine and one lane VM.

The VM reads the bucket with an attached service account (no key file) or a key copied to it once with a secure copy, never through the bucket or a repository; then run `claude` and `/login` on it.

The machines never connect to each other: they meet only through the bucket, where coordinators write requests and the VM's watcher starts the lanes, which write their progress back. No coordinator is given or discovers the VM's address; ssh to the VM is needed only to watch a lane: `ssh vm -t tmux attach -t lane-<slug>`.

A lane runs on one machine only: the first lane machine to write its `host` into the lane starts it, and only `fleet-ledger set <lane> --host <id>` moves it. Full steps are in [docs/ADOPTING.md](docs/ADOPTING.md#across-machines).

## Operating boundaries

Fleet coordinates agent sessions and shared work. It does not define the engineering roles, schedule recurring specialist assignments, or make release decisions for the operator. The coordinator determines the work and can adopt external engineering instructions without changing Fleet itself.

- **Agent support:** the lane command is configurable; the built-in session and coordinator-hook behavior is designed for Claude Code. Other agents may need their own integration.
- **Delivery:** ledger writes use conditional updates. Inbox messages are delivered at least once, so a message can be repeated after an interrupted delivery. Reconcile existing work before repeating side effects.
- **Host ownership:** one host owns a lane. Moving work after a permanent host failure is an explicit operator action, not automatic failover.
- **Permissions:** the default lane command uses Claude Code's `bypassPermissions` mode. Run lanes on trusted hosts with appropriate credentials and scope; Fleet does not enforce a separate agent permission policy.

For setup and recovery procedures, see [docs/ADOPTING.md](docs/ADOPTING.md).

## Commands

| Command | What it does |
| --- | --- |
| `fleet-ledger` | Write messages, requests and lane items; read the ledger |
| `fleet-lane-watch` | Run one agent session per lane with work (lane machine) |
| `fleet-ledger-map` | Serve the read-only lane map |
| `fleet-coord-watch` | Print one line per lane event for a coordinator session |
| `fleet-coord-hook` | Keep a coordinator session's watch running |

## License

[MIT](LICENSE)
