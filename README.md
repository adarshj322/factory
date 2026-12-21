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
factory approve <slug> --by "Your Name" [--github private|public]   # human only
factory new-project --candidate <slug> [--github private|public]   # manual alternative
factory archive --reason market-miss                               # human only
```

After human approval, the next `tick` automatically starts the approved project (local repo, plus GitHub if `--github` was given).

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

### Always-on lifecycle (autonomous features + stop decisions)

When no backlog feature is queued, `tick` runs the **ideate** stage (`factory/prompts/ideate.md`): the executor researches the repository and writes one next-feature line to `state/next-feature.txt`; the factory validates it, appends `- [ ] <feature>` to `backlog.md`, and opens the next cycle. Duplicate, invalid or missing ideas count as failures; the loop backs off by `ideation_cooldown_seconds`, and after `max_ideation_failures` stops the project as `ideation-exhausted`.

The loop also decides when to stop a project automatically. With `completion_gate = true` (default), after each completed cycle (or every `completion_review_every_cycles`) the next `tick` runs the **completion review** stage (`factory/prompts/complete.md`): the executor inspects the repo, README/docs, tests, backlog and thesis, then writes `{"decision":"done"|"continue", ...}` to `state/completion.json`. `done` auto-stops the project with reason `agent-done`; `continue` resumes cycles (including beyond `max_cycles` up to `hard_max_cycles`). Deterministic stop rules also fire for:

- `budget-exhausted` — run + ideation spend reaches `project_budget_usd`
- `blocked` — a cycle hit the no-progress/retry limit
- `ideation-exhausted` — repeated ideation failures without a new feature
- `hard-cycle-limit` — safety ceiling `hard_max_cycles` (default `max_cycles + 15`)
- `cycle-limit` — legacy behavior when `completion_gate = false`

On auto-stop the project is archived and the **best ranked candidate** gets an evidence packet (`packet-ready`), logged in `status`. The loop then waits for the one human gate: `factory approve <slug> --by "Name" [--github public|private]`. After approval the next `tick` starts the project automatically and resumes cycles. If no candidate is `packet-ready`, `tick` queues the top ranked candidate; if none exists, refresh the portfolio with `factory scan`/`rank`.

Configure with `[lifecycle]` in `factory.toml`:

```toml
[lifecycle]
auto_ideate = true
auto_stop = true
auto_start_approved = true
ideation_cooldown_seconds = 1800
ideation_timeout_seconds = 900
max_ideation_failures = 3
completion_gate = true
completion_review_every_cycles = 1
completion_timeout_seconds = 900
hard_max_cycles = 25
```

## Notifications

Every project stop (auto-stop or human archive) sends a notification with the reason, cycle count, and next candidate. Notifications are always:

- appended to `state/notifications.jsonl` and `state/notifications.log`,
- printed as `NOTIFICATION: ...` to stdout/systemd journal.

For a real push, configure `[notifications]` in `factory.toml`:

```toml
[notifications]
command = ["curl", "-sS", "-X", "POST", "-H", "Title: {title}", "-d", "{message}", "https://ntfy.sh/your-topic"]
# or: webhook_url = "https://hooks.slack.com/services/..."
```

`command` is an argv list with `{title}`/`{message}` placeholders; `webhook_url` receives JSON. Test with `factory notify-test`.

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
- The publish stage writes a shadow receipt and, with `[lifecycle] auto_push = true` (default), pushes the current branch to the project repo's `origin` over HTTPS using the authenticated `gh` credential helper. Projects without an `origin` remote skip the push; push failures fail the publish stage and retry with backoff.
- `factory approve` is a CLI trust gate, not cryptographic authentication; restrict workspace access accordingly.
- Ideation relies on the executor writing `state/next-feature.txt` (OpenCode runs with `--auto`; custom executors must permit writes to that path).

## Development

```bash
python3 -m unittest discover -s tests -q
```

## License

MIT
