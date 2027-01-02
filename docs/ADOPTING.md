# Adopting Fleet

Fleet runs Claude Code as long-lived **lanes** on an execution host, fed by coordinators who write **requests** into a shared **ledger**. The intended setup is one lane host and a coordinator on the same or a separate machine. Nothing in the package names a company, project, bucket or account: everything comes from one config file.

Claude Code owns planning, delegation, and native scheduling. Fleet supplies the durable coordination records and session lifecycle; it does not determine the team's engineering priorities or recurring work.

## How it fits together

| Part | What it is | Where it runs |
| --- | --- | --- |
| Ledger | JSON files in a Cloud Storage bucket (or a local folder for a one-machine trial): messages, requests, lanes and their items | The bucket |
| Coordinator | Any person's terminal session that writes requests and lane items with `fleet-ledger` | Any machine with the config file |
| Lane watcher | `fleet-lane-watch`: starts one agent session per lane with work, types new messages into it, clears a lane idle for `idle_days`, ends the session of a lane set to `cleared` | The lane machine, as a user service |
| Lane | A long-running Claude Code chat in tmux (`lane-<slug>`), working in `~/lanes/<slug>/`; it reads its items, does the work, and reports each item's status and verdict back to the ledger | The lane machine |
| Lane map | `fleet-ledger-map`: a read-only web page of requests, lanes and items; each lane folds open to show its items. Cleared lanes, and a request whose lanes are all cleared, are hidden; "show cleared (n)" (`?cleared=1`, keeping `?token=`) shows them, and the counts follow what is on the page | Any machine, port 4310 |
| Coordinator watch | `fleet-coord-watch`: prints one line per event (a lane message, a blocked item, an item whose verdict says it waits on the coordinator, a finished or cleared lane, a lane with no item progress for 45 minutes); run it under the coordinator session's Monitor tool so each line wakes the coordinator | A coordinator's machine |
| Lane guard | `fleet-lane-guard`: a Claude Code PreToolUse hook the installer adds for the `lanes` role; in a session under `lanes.home` it refuses AskUserQuestion and EnterPlanMode and tells the lane to ask with `fleet-ledger ask`, since nobody watches a lane's tmux pane, and refuses a Bash or Monitor command that would print env or secret values into the session or that it cannot check in time | A lane machine |
| Merge gate | `fleet-gh`, linked as `gh` in `~/.local/share/fleet/lane-bin`, which the watcher puts first on a lane's PATH: it covers the lane's scripts and subagents too. It refuses `gh pr merge` while a check or workflow run on the PR's head is unfinished or failed, or when it cannot read them, and pins the merge to that commit. It refuses a merge through `gh api`. A running lane gets it at its next start |
| Coordinator hook | `fleet-coord-hook`: a Claude Code hook the installer adds for the `coordinator` role; in a session marked as a coordinator it tells the session to keep `fleet-coord-watch` running under its Monitor tool and to start it again whenever it expires | A coordinator's machine |

## Prerequisites

| Need | Why |
| --- | --- |
| Linux, run as a normal user (not root) with `curl` | The installer fetches `uv` and, when missing, Python and Claude Code from their official installers |
| `tmux`, or passwordless `sudo` (`sudo -n`) with apt or dnf, on a lane machine | The installer adds `tmux` itself only when it can run `sudo` without a password |
| systemd user services, on a lane or map machine | The watcher and the map run as user units; the installer turns on linger so they survive logout |
| Claude Code signed in with a full `claude` then `/login`, on the lane machine | Lanes are Claude Code chats; a `setup-token` token carries no claude.ai connectors |
| Codex CLI or another verifier, signed in (optional) | The built-in prompt tells lanes to check each item against its done-when and run any verifier set up on the machine; name yours in `lanes.prompt` to be specific |
| For `install.manage_cloud = true`: a Google Cloud project and `gcloud auth login` as someone who can create buckets and service accounts | The installer creates the bucket, the retention rule, the service accounts and their keys |
| Store credentials: `store.credentials` set to a key path (for example `~/.config/fleet/key.json`; with `manage_cloud` the installer writes the key there), or Application Default Credentials (`gcloud auth application-default login`, or a cloud VM with an attached service account) | `gcloud auth login` alone does not give the tools credentials |

## Install

Run this on every machine, with that machine's roles in `install.roles`. One machine can hold all three: `roles = ["coordinator", "lanes", "map"]`. At least one machine has `lanes`, or requests are never picked up; each lane then runs on one machine only (see Across machines).

```sh
cd fleet                          # the fleet package folder
cp fleet.example.toml fleet.toml  # fill in store.bucket and the [install] section
make install                      # checks fleet.toml and this machine, then installs
```

`make install` stops with a message if `fleet.toml` is missing, and runs `make install-check` (which changes nothing) before it installs; pass `CONFIG=path` to use another file. `./install.sh --config fleet.toml` does the same install without `make`.

The installer reads and checks the whole config, the prerequisites it can check without changing anything and your Claude Code settings file, and lists each problem by name (exit 2; `make install` stops there). Then, in order: it turns on linger if a lane or map machine needs it (the one prerequisite it can only prove by doing), creates the cloud resources if asked, installs `tmux` and the tools, proves the tools can read the store with your config, and only then copies the config to `~/.config/fleet/fleet.toml` (mode 600), adds the coordinator hook and the lane guard and writes and starts the user services for the machine's roles. A step that fails stops the install (exit 1). On a lane machine it then checks that Claude Code is signed in; if not, everything is installed but it exits 4 and says to run `claude` and `/login`. Running it again reports `0 change(s)`. `--skip-cloud` leaves cloud resources alone; `--cloud-only` creates the cloud resources and installs the config, but no tools or services, and does not prove the store readable (the next full install does).

The tools land in `uv`'s tool folder (usually `~/.local/bin`). If the installer says to add it to `PATH`, add it to your shell profile and open a new shell before the next step.

## The config file

`~/.config/fleet/fleet.toml` (or `$FLEET_CONFIG`). Only `store.bucket` is required for Cloud Storage.

| `[install]` key (read by the installer only) | Default | Meaning |
| --- | --- | --- |
| `roles` | `["coordinator"]` (the example: all three) | Any of `coordinator` (the `fleet-ledger` command), `lanes` (watcher and tmux), `map` (lane map service) |
| `manage_cloud` | `false` | `true`: the installer creates the bucket, rule, accounts and keys with `gcloud`; `false`: they exist already (for example, your IaC owns them) |
| `project`, `location` | `""`, `US` | Google Cloud project that owns the bucket (required when `manage_cloud`), and bucket location |
| `service_account` | `fleet-agent` | Read and write on the bucket; its key goes to `store.credentials` |
| `map_service_account` | `""` | Read-only account for the map; its key goes to `map.credentials`; required for the `map` role when `manage_cloud` |
| `retention_days` | `1` | `meta/` and `logs/` in the bucket are deleted this many days after they are written; the ledger is never touched |

| Tool key | Default | Meaning |
| --- | --- | --- |
| `store.backend` | `gcs` | `gcs` for a shared bucket, `local` for a one-machine trial |
| `store.bucket` | (required for gcs) | Bucket that holds the ledger |
| `store.prefix` | `ledger/` | Folder inside the bucket |
| `store.credentials` | Application Default Credentials | Service-account key file; keep it out of git |
| `store.path` | (required for local) | Ledger folder for the local backend |
| `lanes.home` | `~/lanes` | One working folder per lane |
| `lanes.command` | `claude --model opus --effort medium --permission-mode bypassPermissions` | The agent each lane runs |
| `lanes.idle_days` | `3` | A lane idle this long is cleared |
| `lanes.poll_seconds` | `10` | How often the watcher reads the ledger |
| `lanes.keep_days` | `0` | Messages older than this are deleted, checked once an hour; `0` keeps them all. A message its lane has not been given yet stays, and requests and lane records are never deleted |
| `lanes.prompt` | built in | Start prompt; placeholders `{lane_name} {lane_slug} {request_name} {request_words}` |
| `lanes.host` | the hostname | This machine's id in the ledger; a lane runs only on the machine it names |
| `lanes.stall_minutes` | `30` | A running lane with open items and nothing new this long (no pane activity, message, move to running or watcher restart) gets a status check typed in, and the coordinators get a `stalled` message; `0` turns it off |
| `lanes.stall_message` | built in | That status check; placeholder `{minutes}` |
| `lanes.path` | `[]`, which means `~/.local/share/mise/shims` when that folder exists | Folders put first on each lane's PATH, in the watcher unit and in every lane session. A lane shell does not read your profile, so tools that mise, nvm or asdf add to your PATH are missing unless their folder is listed here |
| `lanes.tools` | `[]` | Commands every lane needs, such as `["gh", "gcloud", "pulumi"]`; the install (and `--check`) fails, naming the tool, when a lane could not find one on its PATH |
| `lanes.models` | `{}` | Per-role agent settings: a table of role to `model` and/or `effort`, such as `[lanes.models]` then `review = { model = "example-large-model", effort = "high" }`. Roles are lowercase slugs; values are one plain word not starting with a dash. See [Per-lane model and effort](#per-lane-model-and-effort) |
| `map.bind`, `map.port` | `127.0.0.1`, `4310` | Where the lane map listens; any address other than loopback needs `map.token` |
| `map.credentials` | `store.credentials` | A read-only key for the map |
| `map.token` | `""` | Required off loopback (serve it behind TLS); send `Authorization: Bearer <token>` or open the map once with `?token=<token>`, which leaves a cookie so the plain address works in that browser |

Most tool keys can also be set by an environment variable for one run (`FLEET_BUCKET`, `FLEET_LEDGER_PREFIX`, `FLEET_CREDENTIALS`, `FLEET_LANE_CMD`, `FLEET_IDLE_DAYS`, `FLEET_STALL_MIN`, `FLEET_MAP_PORT`, `FLEET_MAP_TOKEN`, and so on); `lanes.prompt`, `lanes.stall_message`, `lanes.path`, `lanes.tools`, `lanes.models` and the `[install]` keys are set only in the file. A value of the wrong type stops every tool with a message naming the key.

## Your first request

```sh
fleet-ledger request hello --name "Hello fleet" --words "Write a hello-world README in the lane folder"
fleet-ledger place hello-readme --name "Hello: README" --request hello \
  --item "Write the README|README.md exists and says hello"
fleet-ledger show                 # the lane is queued, then running within a poll
fleet-ledger lane hello-readme    # the item moves to doing, then done with a verdict
fleet-ledger send hello-readme "Add a second line that says goodbye"
```

Open the lane map at `http://127.0.0.1:4310` to watch it, and attach to the agent itself with `tmux attach -t lane-hello-readme`.

## Across machines

The fleet is multi-machine. Every machine installs the same package with its own `fleet.toml`, and all of them name the same `store.bucket` and `store.prefix` (together, the ledger):

- **Coordinator machines**, any number: each person's machine with roles `["coordinator"]` (add `"map"` on the one that serves the lane map). Several people can coordinate at once.
- **Lane machines**: Linux VMs with systemd and role `["lanes"]`; the usual setup has one. The package does not create them; for example a cloud VM with 4 to 8 vCPU and 16 GB for a handful of lanes.

A lane runs on one machine only. Each lane machine has an id (`lanes.host`, default its hostname). Before a watcher starts a queued lane it writes its id into the lane as `host`, under a condition that fails if another machine wrote first, so when two lane machines see the same new lane exactly one starts it. A watcher never starts, feeds or clears a lane another machine holds, and nothing moves a lane on its own: if a lane machine is gone for good, move its lanes by hand with `fleet-ledger set <lane> --host <other id>` (stop the old session first if that machine still runs it). The lane map shows each lane's machine.

Worked example, one coordinator machine and one lane VM:

| | Coordinator machine | Lane VM |
| --- | --- | --- |
| `store.bucket`, `store.prefix` | the same | the same |
| `store.credentials` | a key file, or empty for Application Default Credentials | empty on a cloud VM with an attached service account, or a key file |
| `[install] roles` | `["coordinator", "map"]` | `["lanes"]` |
| `[map]` | `bind = "0.0.0.0"` and a `token` if you open the map from another computer | not needed |
| After `make install` | mark coordinator sessions (below) | `claude`, then `/login` as the account lanes should use; the install exits 4 until you do |

Getting the key to the VM: best, attach the service account to the VM and leave `store.credentials` empty, so no key file exists; otherwise copy the key once from your own computer with a secure copy (for example `gcloud compute scp key.json vm:~/.config/fleet/key.json`, then `chmod 600` on the VM), never through the bucket, a repository or the package.

The machines never connect to each other. They meet only through the bucket: coordinators write requests, lanes and messages there, the lane VM's watcher reads them and starts the lanes, and the lanes write their progress back. No machine needs another's address and no port is opened between them. You need ssh to the VM only to watch a lane at work: `ssh vm -t tmux attach -t lane-<slug>` (detach with Ctrl-b d; the lane keeps running).

## Making a session a coordinator

On a machine with the `coordinator` role, the installer adds `fleet-coord-hook` to Claude Code's user settings (`~/.claude/settings.json`, or under `$CLAUDE_CONFIG_DIR`), keeping every other setting. Mark a Claude Code session as a coordinator in either of two ways:

- start it with `FLEET_COORDINATOR_SESSION=1 claude`, or
- run `fleet-coord-hook --mark --session <session id>` (or pipe a hook event into `fleet-coord-hook --mark` from your own hook, for example one that asks each session its role).

From then on, at the session's start and with every prompt, the hook tells it to keep `fleet-coord-watch` running under its Monitor tool and to start it again whenever it expires, so the coordinator hears about every blocked, finished, stalled or cleared lane, and one that keeps failing to start (a `start` message after 3 failed starts in a row), without being asked. `fleet-coord-hook --unmark --session <id>` turns it off. Unmarked sessions get nothing from the hook.

## Lanes never sit on a prompt

A lane runs in tmux with nobody watching, so it asks only through `fleet-ledger ask`. On a machine with the `lanes` role the installer adds `fleet-lane-guard --home <lanes.home>` to Claude Code's user settings as a PreToolUse hook on AskUserQuestion, EnterPlanMode, Bash and Monitor: in a session under `lanes.home` it refuses the tool and tells the lane to use `fleet-ledger ask`; every other session passes. ExitPlanMode is left alone, so a lane that somehow entered plan mode can still leave it; its approval dialog is reported like any other prompt.

A lane's session is kept as a transcript, so for Bash and Monitor calls (the lane's own and its subagents') the guard reads the shell command and refuses it when it would print environment or secret values into the session, or when it cannot be checked within seven seconds (Claude Code lets a call through when its hook runs out of time). The sources it knows: a Cloud Run, Cloud Functions or App Hosting resource read by `gcloud ... describe`, a JSON or YAML `list`, or the REST API; `gcloud secrets versions access` and `auth print-access-token`; `doppler secrets` get, set, download and the bare table; `firebase ...:secrets:access`; `printenv`, a bare `env`, `export -p`, `declare -p`, `ps e` and a process's `environ` file; and `--log-http` or `curl -v` with a token. It follows where the output ends up, not the filter on the way, because filters miss things: one dropped an App Hosting build's `config.env` and printed its `config.effectiveEnv`, another matched env names with jq and a secret's name matched too. Such output passes when it goes straight into `fleet-env-names` (names only, marked "secret ref" or "value"), into a program that prints only a count or a digest (`wc`, `sha256sum`, `grep -q`), into a file, or into a variable that is then used rather than shown (`curl -H "Authorization: Bearer $t"`). A `--format='value(...)'` naming no env, spec or template field is not a dump. Anything else reaching the screen or stderr, through jq, python or tee or not, is refused with the reason and these ways round it. It is a seatbelt against accidents, not a sandbox: a value kept in a file and printed by a later command is not followed. It applies only to sessions whose folder (the hook event's `cwd`) is under `lanes.home`.

If a lane's pane still stops at an interactive prompt (a trust, permission or y/n question), `fleet-lane-watch` sees it once the pane has been quiet for 20 seconds (`FLEET_PROMPT_QUIET_S`) with the prompt in its bottom lines, writes a `prompt` message to the ledger, once per distinct prompt, and types no status check into it. `fleet-coord-watch` prints `PROMPT <lane> | <prompt text>`; answer with `fleet-ledger send <lane> "..."` or attach to the lane's tmux session.

Text left unsent in an idle Claude Code session's input box counts as such a prompt too (an Enter that did not register). The watcher also checks every Enter it sends: if the text it typed still sits in the input box a moment later (`FLEET_ENTER_CHECK_S`, default 1 second), and the session is not working, it sends the Enter again, up to three times in all.

## One lane cannot starve the host

Every process a lane starts (subagents, the verifier, test runs, builds) runs in the lane's own systemd user scope, `lane-<slug>.scope`, inside `fleet.slice`; the watcher wraps the lane command in `systemd-run --user --scope`. Above `lanes.memory_high` (default 5G) the lane is throttled; above `lanes.memory_max` (default 6G) the kernel kills its largest process and the lane goes on (`OOMPolicy=continue`). The installer writes `fleet.slice` with `lanes.memory_high_total` and `lanes.memory_max_total` (defaults 70% and 75% of the host) for all lanes together, so ssh, the watcher and docker keep the rest, and asks systemd-oomd to end the lane under the most memory pressure once the slice's pressure stays above 50% for 20 seconds. The defaults fit a 16 GB host running about 8 lanes; size them in `fleet.toml` for others, or set the lane values to `""` to run lanes without limits. The install fails when a lane scope's limit would not hold (no systemd-run, or the memory controller not delegated to the user's systemd), and notes when systemd-oomd is not running (install it as root: `apt-get install systemd-oomd`). A lane's scope is stopped with its session, so a server or test run it left behind ends too. Lanes started before this was installed keep running outside a scope until their next start.

The watcher also reports, through the ledger with the lane host's id in place of a lane, so `fleet-coord-watch` prints `MSG <host> memory | ...` or `MSG <host> containers | ...`:
- `memory`: the host's memory pressure (`some avg60` in `/proc/pressure/memory`) held at `lanes.pressure_avg60` percent (default 10) or more for a minute, once per episode, naming the lanes and processes that hold the most memory. The check runs before each pass reads the ledger and is also written to the watcher's journal.
- `containers`: running docker containers older than `lanes.container_hours` (default 4) that no live lane owns, once each. A container belongs to a lane when it carries `--label fleet.lane=<slug>` (the start prompt asks lanes to set it) or is a compose project under `lanes.home/<slug>`. Docker runs containers outside every lane's limit, so nothing stops them automatically; remove them with `docker rm -f`.

## What a lane does

1. The watcher sees the lane `queued`, creates `~/lanes/<slug>/`, starts the agent in tmux with the start prompt, and marks it `running`.
2. The lane reads its items with `fleet-ledger lane <slug>` and works them like a normal chat: shells, subagents and scripts, and a verifier on its own work before it marks an item done.
3. It sets an item to `doing` the moment it starts or resumes it (a released block included), and reports each item with `fleet-ledger item <slug> "<title>" --status doing|done|blocked --verdict "<text>"`; whenever it waits on the coordinator it runs `fleet-ledger ask <slug> "<what it needs>"` (with `--item "<title>"` when that item is blocked), so the coordinator watch wakes the coordinator.
4. Messages sent with `fleet-ledger send` are typed into the running session; `fleet-ledger place` on a lane that already has items sends it the new ones the same way, with the request's name and words when they come from another request. Item titles in a lane are unique. A lane quiet for `stall_minutes` with open items gets a status check.
5. When every item is done and the session goes quiet, the lane turns `idle`; a new item or message wakes it. After `idle_days` without activity the session is closed and the lane is `cleared`. `fleet-ledger set <lane> --state cleared` closes it sooner: the watcher on the lane's machine ends the session within a poll, after sending any Enter a message it typed still owes, and the lane stays `cleared`. A new item (`place` with an item the lane lacks) or a message (`send`) queues a cleared or idle lane again; a `place` that only changes `--role`, `--model` or `--effort` leaves it `idle` or `cleared` and says so, and the new settings are used from its next start. Requests and lane records are never deleted; old messages are, when `keep_days` is set.

The lane folder starts empty: the package does not fetch code for a lane. Say in the request's words or the lane's items where the code is (for example, a repository and branch to clone), or set it in `lanes.prompt`. The bucket holds only the ledger; keep source code, credentials and sensitive context in their authorized locations.

## Per-lane model and effort

By default every lane runs `lanes.command` as written. To give a lane its own agent settings, place it with any of:

```sh
fleet-ledger place api-review --name "API: review" --request api --role review   # the role's row on the lane machine
fleet-ledger place api-fix --name "API: fix" --request api --model example-model --effort high   # the lane's own
fleet-ledger place api-fix --name "API: fix" --request api --model ""            # clear the lane's own model
```

Each is stored on the lane record, kept by a later `place` that leaves it out, and cleared with `""`. When the watcher starts the lane's session it resolves the model and the effort separately: the lane's own value, else the value in the row for the lane's role in that machine's `[lanes.models]`, else whatever `lanes.command` has. It then sets the option in the command's first simple command (up to any `;`, `&`, `|`, newline, redirection or `--`): `--model X`, `--model=X` or a bare `--model` gets the new value, and an option the command lacks is added at the end of that first command; every other part of the command is left as written. Fleet does not know which options take a value, so keep words shaped like `--model` or `--effort` out of other options' values in `lanes.command`. A lane with no value from either place runs `lanes.command` byte for byte. The values each session started with are written on the lane as `launched`; the lane map shows them, with the lane's role, while the session is up (running or idle; nothing for a session started before this version), and the placed values otherwise.

```toml
[lanes.models]
review = { model = "example-large-model", effort = "high" }
docs = { effort = "low" }    # keeps the command's model
```

`[lanes.models]` is per machine: the row used is the one on the machine that runs the lane, so keep the rows the same on every lane machine. A role that machine has no row for leaves the command unchanged and is noted in the watcher log. A running session keeps the model it started with; a new value takes effect the next time the lane's session starts. That happens when the lane's session has been closed (after `idle_days`, or within a poll of `fleet-ledger set --state cleared`) and the lane is queued again (a new item, a message, or `fleet-ledger set <lane> --state queued`), or at once when you end the session on the lane machine with `tmux kill-session -t lane-<slug>`: the watcher starts a running or queued lane again within a poll, with the new settings and (for Claude Code) `--continue`, so the conversation resumes. Fleet passes the options through without knowing which models exist, so a lane command whose agent does not take `--model` and `--effort` should not be given these settings. A config with a mistake in `[lanes.models]` stops every tool with a message naming it, and a tool installed before this feature refuses the table as an unknown key, so upgrade the package on a machine before adding the table to its `fleet.toml`.

## Coordinating an ongoing engineering team

Fleet works without an external engineering instruction library. If the coordinator should proactively maintain an engineering ecosystem instead of waiting for one-off requests, it can adopt [Agentic Engineering](https://github.com/hibeekaey/agentic-engineering).

For example, tell the coordinator:

> Adopt the Agentic Engineering operating instructions. Discover my authorized repositories and infrastructure first. Generate the context needed by the specialists, then coordinate ongoing QA, SRE, principal engineering, and implementation work using Fleet. Use your native scheduling capabilities to create recurring assignments and record their outcomes.

The coordinator selects the roles and cadence. It provides each lane the relevant private context, a concrete assignment, and a verifiable definition of done. Claude Code's native scheduling is responsible for when recurring assignments become due; the Fleet watcher only processes work placed in the ledger.

A lane uses the verifier available on its machine when appropriate. The lane command, `--model`/`--effort` on `place` and `[lanes.models]` set the primary agent's model and effort, not the verifier's; specify any required verifier and its settings in the assignment or `lanes.prompt`. Review the actual evidence before accepting the work.

If you also need to synchronize approved memory, skills, instructions, or MCP configuration across local agents, consider [Agent Sync](https://github.com/hibeekaey/agent-sync). It is optional and operates separately from Fleet's ledger. Configure the tools and context on the lane host itself; neither project automatically copies credentials or transfers the other project's state between machines.

See [the companion-project guide](https://github.com/hibeekaey/agentic-engineering/blob/main/docs/using-together.md) for the wider adoption example.
