# Factory

Portable autonomous software factory, packaged as a CLI, an **Agent Skill**, and an **MCP stdio server** for OpenCode, Claude Code, Codex, or any harness that can run a command.

The factory selects what to build from scored opportunity research, then runs crash-safe feature cycles: **research → plan → build → verify → review → shadow-publish**. Human-only gates stay on the CLI and are never exposed as MCP tools.

## Quickstart

Python 3.11+, standard library only.

```bash
pip install -e .            # or run `python3 -m factory ...` from the repo
mkdir my-workspace && cd my-workspace
cp /path/to/factory-repo/factory.example.toml factory.toml
cp /path/to/factory-repo/backlog.example.md backlog.md
factory init
```

Edit `factory.toml` to point `[project] repo` at a git repository you want the factory to work on.

## Selection stage

```bash
factory scan --report research_report.md     # scored top-10 table + profiles
factory scan --json candidates.json          # structured candidates
factory rank                                 # 65/35 rubric + gates/floors/hype cap
factory candidates
factory evidence <slug>                      # writes evidence/<slug>.md packet
```

Human go is required before a project is created:

```bash
factory approve <slug> --by "Your Name"      # human only
factory new-project --candidate <slug> [--github private|public]
factory archive --reason market-miss         # human only
```

## Build loop

```bash
factory tick                                 # one stage per call; opens next backlog item
factory new-cycle --feature "<feature>"
factory status
factory check                                # watchdog
factory pause | resume
FACTORY_DRY_RUN=1 factory tick               # mechanics test, no model calls
```

State lives in the workspace (`state/journal.db`, `runs/`, `evidence/`). `factory tick` is long-running (up to `stage_timeout_seconds`, default 45 min) — run it from a timer/cron, or start it detached.

## Executors

Set `[executor] kind` in `factory.toml`:

- **`opencode`** — default; `opencode run --standalone --archived --format json --auto ...`. Tested with OpenCode.
- **`claude`** — `claude -p "<prompt>" --output-format json`. Best-effort adapter; verify your installed Claude Code CLI flags.
- **`codex`** — `codex exec --json "<prompt>"`. Best-effort adapter; verify your installed Codex CLI flags.
- **`custom`** — argv list where `{prompt}` and `{title}` are substituted, e.g. `["my-harness", "run", "--title", "{title}", "{prompt}"]`.

The worker runs in the project repo; the calling harness can be any of them.

## MCP server

```bash
factory mcp
```

Example MCP stdio config (use your workspace path as cwd or set `FACTORY_HOME`):

```json
{
  "mcpServers": {
    "factory": {
      "command": "factory",
      "args": ["mcp"],
      "env": {"FACTORY_HOME": "/path/to/my-workspace"}
    }
  }
}
```

Exposed tools: `factory_status`, `factory_candidates`, `factory_scan`, `factory_rank`, `factory_evidence`, and `factory_tick` (detached background tick, refused when paused). `approve`, `archive`, `confirm-release`, `retry`, `abort-cycle` and `new-project` remain CLI-only.

## Agent Skill

`skills/factory/SKILL.md` is a portable Agent Skill. Copy it to your harness's skills directory or install from this repo through `npx skills`; the skill explains the same commands and the human-only gates.

## Workspace layout

```
factory.toml        workspace config (see factory.example.toml)
backlog.md          human-authored feature queue
state/journal.db    SQLite journal
runs/               per-stage receipts
evidence/           candidate evidence packets
factory/prompts/    bundled stage prompts (or override in workspace prompts/)
```

## Limits and notes

- `opencode` is the only executor exercised in this repo's tests; `claude`/`codex`/`custom` command builders and output parsers are tested, but live harness flags were not verified on machines without those CLIs installed.
- `factory new-project --github` creates the repo via `gh` and pushes over HTTPS using the authenticated `gh` credential helper.
- Phase 0 publish is a **shadow receipt**; the loop does not push project branches automatically.
- `factory approve` is a CLI trust gate, not cryptographic authentication; restrict workspace access accordingly.

## Development

```bash
python3 -m unittest discover -s tests -q
```

## License

MIT
