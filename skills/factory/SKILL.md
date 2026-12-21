---
name: factory
description: Portable autonomous software factory. Scan and rank project candidates, write evidence packets, start build cycles, and check status from any coding-agent harness via CLI or MCP.
---

# Factory

Use the factory to select what to build and run repeated **research → plan → build → verify → review → shadow-publish** cycles, or to manage candidates for a new project.

## Setup

1. Copy `factory.example.toml` to `<workspace>/factory.toml` (or set `FACTORY_HOME=<workspace>`).
2. Create a workspace directory with `factory.toml`, `backlog.md`, and the target repo.
3. Run `factory init` once.
4. Run commands from that workspace, or install the package: `pip install -e .` (console script `factory`).

## Candidate selection (safe for agents)

```bash
factory scan --report path/to/research_report.md
# or: factory scan --json candidates.json
factory rank
factory candidates
factory evidence <slug>
```

Ranking uses the 65-point star-growth / 35-point durable-adoption rubric with gates, sub-criterion floors, adoption floor and 49-point hype cap. `factory approve <slug> --by "<human>" [--github public|private]` is the human go; a following tick starts the approved project automatically.

## Human-only gates

Never run these unless a human explicitly instructed the exact action:

- `factory approve <slug> --by "<human name>"` — human go for a new project
- `factory new-project --candidate <slug> [--github private|public]`
- `factory archive --reason ...`
- `factory confirm-release --by "<human name>"`

If a candidate is unranked, parked or requires approval, stop and report the evidence packet path to the human.

## Build loop (may be run from any harness)

```bash
factory tick                              # one stage per invocation; opens next backlog item
factory new-cycle --feature "<feature>"   # or enqueue in backlog.md
factory status
FACTORY_DRY_RUN=1 factory tick            # mechanics test without model calls
```

`factory tick` is long-running (up to stage_timeout_seconds, default 45 min). Prefer a timer/cron or detached background tick; use MCP `factory_tick` for async start.

When backlog is empty, `tick` automatically runs the **ideate** stage to research and append one next feature; after repeated failures it stops the project. After each completed cycle, `tick` runs the **completion review** stage: the agent inspects README/docs/tests/backlog and decides `done` (auto-archives with reason `agent-done`) or `continue`. Deterministic stop rules also cover budget exhaustion, blocked cycles, ideation exhaustion, and a `hard_max_cycles` safety ceiling, then prepare the next ranked candidate's evidence packet. Only `factory approve` (human go) starts the next project — never run it automatically. Every stop emits a notification with reason/next candidate to `state/notifications.log` plus configured `[notifications]` command/webhook. The publish stage auto-pushes verified commits to `origin` when `[lifecycle] auto_push = true` (default).

## MCP server

Run `factory mcp` over stdio. Tools exposed:

- `factory_status`
- `factory_candidates`
- `factory_scan` (`report` or `json_path`)
- `factory_rank`
- `factory_evidence` (`slug`)
- `factory_tick` (detached background tick; refused when paused)

Human-only gates are not exposed as MCP tools.

## Executors

Set `[executor] kind` to `"opencode"`, `"claude"`, `"codex"`, or `"custom"` in `factory.toml`. `custom` takes an argv list with `{prompt}` and `{title}` placeholders. Verify your harness's non-interactive flags before a live cycle.
