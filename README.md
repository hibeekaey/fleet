# fleet

A file ledger, long-running lanes and a read-only lane map for coordinated coding agents.

People write requests into a shared ledger; one machine runs a long-running Claude Code chat per lane, which works its items and reports back; a coordinator session watches every lane and routes what comes up. One install script and one config file set it up on any machine.

## Install

```sh
cp fleet.example.toml fleet.toml   # fill it in
./install.sh --config fleet.toml --check
./install.sh --config fleet.toml
```

Read [docs/ADOPTING.md](docs/ADOPTING.md) for the parts, prerequisites, config and first request.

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
