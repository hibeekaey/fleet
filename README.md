# Fleet

![Fleet: persistent coordination](docs/social-preview.png)

**Coordinate long-running Claude Code sessions without losing track of the work.**

One coding session is enough for a single task. When work spans several repositories, systems, or independent assignments, the coordinator needs a durable record of who is doing what, which decisions are pending, and what has actually been verified. Fleet provides that shared working state.

A person describes the work to a coordinator. The coordinator creates requests and assigns work to **lanes**: persistent Claude Code sessions, each with its own working directory. A shared file ledger carries assignments, messages, progress, and verdicts between the coordinator and the lanes. A watcher starts and manages the sessions; a read-only lane map makes their progress visible.

Fleet uses Claude Code for reasoning, delegation, and native scheduling. Its purpose is coordination and session management, not replacing the agent's own capabilities.

[![CI](https://github.com/hibeekaey/fleet/actions/workflows/ci.yml/badge.svg)](https://github.com/hibeekaey/fleet/actions/workflows/ci.yml)

## Why Fleet

- **Continuity:** lanes can receive more work without starting a new conversation for every assignment. The ledger survives session closure and machine restarts.
- **Coordination:** a coordinator can distribute independent work, see blocked items, receive requests for decisions, and review reported outcomes.
- **Visibility:** the read-only lane map exposes requests, lanes, item status, and verdicts without giving the viewer write access. Cleared lanes, and requests whose lanes are all cleared, are hidden until you follow its "show cleared (n)" link, so the map stays the size of the live work.
- **Separation:** source code moves through source control; the ledger carries coordination data rather than source files. Coordinator and execution machines do not need direct network access to one another.

The intended deployment is one execution host running the lanes, with one or more coordinator sessions on the same or other machines.

## Architecture

![Fleet architecture: a coordinator and lane map on a work machine, the ledger in an object store, and a watcher with long-running lane sessions on a lane host](docs/images/architecture.png)

| No | From | To | What moves |
| --- | --- | --- | --- |
| 1 | Person | Coordinator | The person asks for work in plain words. |
| 2 | Coordinator | Ledger | The coordinator writes messages, requests, lane items and inbox files under a write condition; its coordinator watch reads lane events back. |
| 3 | Lane map | Ledger | The lane map reads the request and lane objects. |
| 4 | Watcher | Ledger | The watcher reads lanes and inbox files, writes each lane's state and notes a stalled lane. |
| 5 | Watcher | Lane session | The watcher starts and feeds the lane session, prompts it when stalled and ends it after three idle days or when the lane is cleared. |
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

Use one execution host (role `lanes`) and one or more coordinator machines (role `coordinator`, optionally `map`). A single Linux machine can also hold all three roles. When machines are separate, each installs Fleet with its own `fleet.toml` and uses the same `store.bucket` and `store.prefix`. Fleet can record lane ownership across multiple lane hosts, but the intended deployment needs only one. Fleet does not provision the VM.

The VM reads the bucket with an attached service account (no key file) or a key copied to it once with a secure copy, never through the bucket or a repository; then run `claude` and `/login` on it.

The machines never connect to each other: they meet only through the bucket, where coordinators write requests and the VM's watcher starts the lanes, which write their progress back. No coordinator is given or discovers the VM's address; ssh to the VM is needed only to watch a lane: `ssh vm -t tmux attach -t lane-<slug>`.

A lane runs on one machine only: the first lane machine to write its `host` into the lane starts it, and only `fleet-ledger set <lane> --host <id>` moves it. Full steps are in [docs/ADOPTING.md](docs/ADOPTING.md#across-machines).

## Design choices

| Responsibility | Owner |
| --- | --- |
| Understand the request, choose an approach, delegate and schedule | Claude Code coordinator |
| Track requests, assignments, messages, status and verdicts | Fleet ledger |
| Start, feed, monitor and close persistent lane sessions | Fleet watcher |
| Implement work and produce verification evidence | Lane agents and their configured verifiers |
| Review outcomes and authorize releases | Coordinator and operator |

Claude Code is a deliberate execution environment, not a temporary limitation awaiting a multi-agent runtime. Its native scheduling capabilities can be used to create recurring work; Fleet does not need a separate scheduler. Likewise, one execution host is the intended setup, so automatic host failover is outside the design.

The lane command is configurable, with Opus at medium effort and `bypassPermissions` as the default. Each lane can run its own model and effort: give it `--model` and `--effort` when you place it, or a `--role` whose row in the lane machine's `[lanes.models]` sets them; the watcher sets `--model` and `--effort` in the lane command from those, and a lane with neither runs the command exactly as written. The lane map shows each lane's model. A lane can invoke Codex or another configured verifier; Fleet does not prescribe the verifier's model or reasoning effort. The coordinator must evaluate verification evidence, not assume a successful verdict proves the intended outcome.

Lanes run unattended, so a lane never waits at a prompt: it asks only through `fleet-ledger ask`, which reaches the coordinator's watch within a minute. On a lane machine the installer adds `fleet-lane-guard` to Claude Code, which refuses AskUserQuestion and entering plan mode in any session under `lanes.home` and points it at `fleet-ledger ask`. The same guard refuses a shell command that would print environment or secret values into a lane's session (a Cloud Run or App Hosting resource dump, `doppler secrets get`, `printenv`) unless its output goes straight into `fleet-env-names`, which prints the names only, or into a file or variable. A command it cannot check in time is refused too. Should a lane's pane still stop at an interactive prompt (a trust, permission or y/n question), `fleet-lane-watch` writes a `prompt` message to the ledger, once per distinct prompt, and `fleet-coord-watch` prints `PROMPT <lane> | <prompt text>` so the coordinator answers it.

One lane cannot starve the lane host: each lane runs with everything it starts in its own systemd scope with a memory limit, all lanes together sit in one slice with a limit of their own, and systemd-oomd ends the lane under the most memory pressure instead of letting the host thrash. The watcher reports sustained host memory pressure, naming the heaviest lanes, and docker containers no live lane owns; see [docs/ADOPTING.md](docs/ADOPTING.md#one-lane-cannot-starve-the-host).

Ledger writes use conditional updates. Inbox delivery is at least once, so an interrupted delivery can repeat a message. Reconcile existing work before repeating side effects. If an execution host needs replacing, ownership can be reassigned explicitly. Use trusted hosts with appropriate credentials and scope; Fleet does not enforce a separate agent permission policy.

For setup and recovery procedures, see [docs/ADOPTING.md](docs/ADOPTING.md).

## Related projects

Fleet coordinates work. Two independent companion projects address the instructions that guide the work and the knowledge that agents bring to it.

| Project | Problem it solves |
| --- | --- |
| [Agentic Engineering](https://github.com/hibeekaey/agentic-engineering) | Define the engineering team's responsibilities, research practices, architectural judgment, and delivery expectations. |
| [Agent Sync](https://github.com/hibeekaey/agent-sync) | Synchronize durable memory, instructions, skills, and MCP configurations across coding agents. |
| **Fleet** | Coordinate persistent Claude Code lanes using a shared ledger. |

A coordinator can adopt Agentic Engineering's instructions, discover the organization, and place specialist work into Fleet. Agent Sync can supply appropriate shared knowledge to agents on a configured machine. Neither project is a Fleet dependency.

See [using the projects together](https://github.com/hibeekaey/agentic-engineering/blob/main/docs/using-together.md) for an optional engineering-team example.

## Commands

| Command | What it does |
| --- | --- |
| `fleet-ledger` | Write messages, requests and lane items; read the ledger |
| `fleet-lane-watch` | Run one agent session per lane with work (lane machine) |
| `fleet-ledger-map` | Serve the read-only lane map |
| `fleet-store` | Read the store directly (`ls`, `cat`, `grep` by bucket path, e.g. `fleet-store ls ledger/messages`) with the package's own client; no rclone |
| `fleet-lane-mcp` | An MCP server for one lane (`fleet-lane-mcp LANE`): read its items, set their status, ask the coordinators; fleet-ledger is run from an argument list, never a shell. For a lane started without a shell (see `[lanes.overrides]`) |
| `fleet-coord-watch` | Print one line per lane event for a coordinator session |
| `fleet-coord-hook` | Keep a coordinator session's watch running |
| `fleet-lane-guard` | Refuse dialogs (AskUserQuestion, plan mode) in a lane session, and shell commands that would print env or secret values into it (lane machine) |
| `fleet-gh` | The `gh` a lane finds first: `gh pr merge` goes through only when every workflow run and check on the PR's head has finished and passed; any other write to main through `gh api` is refused; everything else goes to the real gh (lane machine) |
| `fleet-env-names` | Read a resource or environment dump on stdin and print the variable names only, never a value |

## License

[MIT](LICENSE)
