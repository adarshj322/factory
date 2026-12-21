#!/usr/bin/env python3
"""Portable autonomous software factory supervisor.

Crash-only design: one tick = one stage. Every invocation re-derives what to do
from the SQLite journal. A cron/systemd timer or detached `factory tick` is the
clock. Human-only commands (approve, archive, confirm-release, new-project)
stay on the CLI and are not exposed as MCP tools.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


def _detect_root() -> Path:
    env = os.environ.get("FACTORY_HOME") or os.environ.get("FACTORY_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "factory.toml").exists():
        return cwd
    if (PACKAGE_ROOT / "factory.toml").exists():
        return PACKAGE_ROOT
    return cwd


def _detect_prompts(root: Path) -> Path:
    env = os.environ.get("FACTORY_PROMPTS_DIR")
    if env:
        return Path(env).expanduser().resolve()
    package_prompts = Path(__file__).resolve().parent / "prompts"
    for cand in (root / "prompts", package_prompts, PACKAGE_ROOT / "prompts"):
        if cand.is_dir():
            return cand
    return package_prompts


ROOT = _detect_root()
CONFIG_PATH = Path(os.environ.get("FACTORY_CONFIG") or ROOT / "factory.toml")
STATE_DIR = Path(os.environ.get("FACTORY_STATE_DIR") or ROOT / "state")
DB_PATH = STATE_DIR / "journal.db"
LOCK_PATH = STATE_DIR / "factory.lock"
PAUSE_PATH = STATE_DIR / "PAUSED"
ALERTS_PATH = STATE_DIR / "alerts.log"
RUNS_DIR = ROOT / "runs"
PROMPTS_DIR = _detect_prompts(ROOT)
BACKLOG_PATH = Path(os.environ.get("FACTORY_BACKLOG") or ROOT / "backlog.md")
EVIDENCE_DIR = ROOT / "evidence"
PROJECTS_DIR = ROOT / "projects"

# Selection rubric: 65 star-growth + 35 durable-adoption points (see final report).
STAR_CRITERIA = {"demo": 15, "distribution": 15, "category_wedge": 15,
                 "repeat_loop": 15, "factory_speed": 5}
ADOPTION_CRITERIA = {"star_to_use": 15, "verification": 10, "contributors": 10}
GATE_KEYS = ["G1_factory_feasible", "G2_wedge", "G3_independent_demand", "G4_organic"]

STAGES = ["research", "plan", "build", "verify", "review", "publish"]
RETRY_BACKOFF = [30, 120, 300]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_config() -> dict:
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def connect() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS project (
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE, repo TEXT NOT NULL, thesis TEXT,
  status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
  completed_at TEXT, archive_reason TEXT);
CREATE TABLE IF NOT EXISTS cycle (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, n INTEGER NOT NULL,
  feature TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
  tests_hash TEXT, opened_at TEXT NOT NULL, closed_at TEXT,
  UNIQUE(project_id, n));
CREATE TABLE IF NOT EXISTS run (
  id INTEGER PRIMARY KEY, cycle_id INTEGER NOT NULL, stage TEXT NOT NULL,
  attempt INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'running',
  session_id TEXT, pid INTEGER, started_at TEXT NOT NULL, deadline_at REAL,
  exit_code INTEGER, outcome TEXT, cost_usd REAL DEFAULT 0,
  output_hash TEXT, receipt TEXT);
CREATE TABLE IF NOT EXISTS event (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, kind TEXT NOT NULL,
  run_id INTEGER, payload TEXT);
CREATE TABLE IF NOT EXISTS candidate (
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT NOT NULL, pitch TEXT,
  profile TEXT, target_user TEXT, demand_evidence TEXT, competitors TEXT,
  wedge TEXT, distribution TEXT, mvp TEXT, risks TEXT, falsification TEXT,
  sources TEXT, scores TEXT, gates TEXT, hype_cap INTEGER DEFAULT 0,
  report_path TEXT, verdict TEXT, status TEXT NOT NULL DEFAULT 'scanned',
  total REAL, adoption REAL, score_detail TEXT, created_at TEXT NOT NULL,
  updated_at TEXT, ranked_at TEXT, evidence_path TEXT,
  approved_by TEXT, approved_at TEXT, kill_reason TEXT, github_visibility TEXT);
CREATE TABLE IF NOT EXISTS discovery (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
  status TEXT NOT NULL, session_id TEXT, cost_usd REAL DEFAULT 0,
  receipt TEXT, idea TEXT, error TEXT, started_at TEXT NOT NULL,
  finished_at TEXT);
CREATE TABLE IF NOT EXISTS completion (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, attempt INTEGER NOT NULL,
  cycle_n INTEGER, status TEXT NOT NULL, decision TEXT, summary TEXT, gaps TEXT,
  session_id TEXT, cost_usd REAL DEFAULT 0, receipt TEXT, error TEXT,
  started_at TEXT NOT NULL, finished_at TEXT);
"""


def meta_get(con: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def log_event(con: sqlite3.Connection, kind: str, run_id: int | None = None, payload: dict | None = None) -> None:
    con.execute("INSERT INTO event(ts, kind, run_id, payload) VALUES(?,?,?,?)",
                (utcnow(), kind, run_id, json.dumps(payload or {}, sort_keys=True)))


def notify(con: sqlite3.Connection, cfg: dict, title: str, message: str,
           payload: dict | None = None) -> dict:
    """Persist a notification and fan it out to optional command/webhook hooks."""
    ncfg = cfg.get("notifications") or {}
    entry = {"ts": utcnow(), "title": title, "message": message,
             "payload": payload or {}}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    jsonl = STATE_DIR / "notifications.jsonl"
    with jsonl.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
    log = STATE_DIR / "notifications.log"
    with log.open("a", encoding="utf-8") as f:
        f.write(f"{entry['ts']} {title}: {message}\n")
    print(f"NOTIFICATION: {title} — {message}")
    log_event(con, "notification",
              payload={"title": title, "message": message,
                       "reason": (payload or {}).get("reason")})
    result: dict = {"path": str(jsonl), "title": title, "message": message,
                    "command": None, "webhook": None}
    cmd = ncfg.get("command")
    if isinstance(cmd, list) and cmd:
        argv = [str(a).replace("{title}", title).replace("{message}", message)
                for a in cmd]
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=20)
            result["command"] = {"exit": res.returncode,
                                 "stderr": (res.stderr or "")[-300:]}
        except Exception as e:
            result["command"] = {"error": str(e)}
    url = ncfg.get("webhook_url")
    if url:
        try:
            data = json.dumps(entry).encode()
            req = urllib.request.Request(
                str(url), data=data,
                headers={"Content-Type": "application/json", "User-Agent": "factory"},
                method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                result["webhook"] = {"status": r.status}
        except Exception as e:
            result["webhook"] = {"error": str(e)}
    return result


def protected_manifest(paths: list[str], base: Path) -> str:
    """Hash every protected file that exists now, keyed by relative path."""
    manifest = {}
    for rel in sorted(paths):
        p = base / rel
        if p.is_file():
            manifest[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file():
                    manifest[str(f.relative_to(base))] = hashlib.sha256(f.read_bytes()).hexdigest()
    return json.dumps(manifest, sort_keys=True)


def protected_changed(recorded: str | None, paths: list[str], base: Path) -> list[str]:
    """Existing protected files that were edited or deleted. New files are allowed."""
    old = json.loads(recorded or "{}")
    new = json.loads(protected_manifest(paths, base))
    return sorted(k for k, v in old.items() if new.get(k) != v)


def active_project(con: sqlite3.Connection) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM project WHERE status IN "
                       "('active','release-proposed') ORDER BY id DESC LIMIT 1").fetchone()


def open_cycle(con: sqlite3.Connection, project_id: int) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM cycle WHERE project_id=? AND status='open' "
                       "ORDER BY n DESC LIMIT 1", (project_id,)).fetchone()


def last_run(con: sqlite3.Connection, cycle_id: int) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM run WHERE cycle_id=? ORDER BY id DESC LIMIT 1",
                       (cycle_id,)).fetchone()


def stage_runs(con: sqlite3.Connection, cycle_id: int, stage: str) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM run WHERE cycle_id=? AND stage=? ORDER BY id",
                       (cycle_id, stage)).fetchall()


def next_stage(con: sqlite3.Connection, cycle_id: int) -> str | None:
    for stage in STAGES:
        runs = stage_runs(con, cycle_id, stage)
        if any(r["status"] == "done" for r in runs):
            continue
        return stage
    return None


def attempt_no(con: sqlite3.Connection, cycle_id: int, stage: str) -> int:
    return len(stage_runs(con, cycle_id, stage)) + 1


def render_prompt(con: sqlite3.Connection, project: sqlite3.Row, cycle: sqlite3.Row, stage: str) -> str:
    template = (PROMPTS_DIR / f"{stage}.md").read_text()
    prior = []
    for s in STAGES[:STAGES.index(stage)]:
        for r in stage_runs(con, cycle["id"], s):
            if r["status"] == "done" and r["receipt"]:
                receipt = Path(r["receipt"])
                if receipt.exists():
                    prior.append(f"### {s} (run {r['id']})\n{receipt.read_text()[:3000]}")
    text = (template
            .replace("{{THESIS}}", project["thesis"] or "")
            .replace("{{FEATURE}}", cycle["feature"])
            .replace("{{CYCLE_N}}", str(cycle["n"]))
            .replace("{{PRIOR}}", "\n\n".join(prior) or "(first stage of the cycle)")
            .replace("{{REPO}}", project["repo"]))
    return text


def parse_run_output(stdout: str) -> dict:
    """Parse OpenCode `run --format json` event lines."""
    session, cost, texts, errors = None, 0.0, [], []
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        session = session or ev.get("sessionID")
        kind = ev.get("type")
        part = ev.get("part") or {}
        if kind == "text":
            texts.append(part.get("text", ""))
        elif kind == "step_finish":
            try:
                cost += float(part.get("cost") or 0)
            except (TypeError, ValueError):
                pass
        elif kind == "error":
            errors.append(str(ev.get("error")))
    return {"session": session, "cost": cost, "text": "\n".join(texts), "errors": errors}


def executor_settings(cfg: dict) -> dict:
    """Return executor config; supports new [executor] and legacy [opencode]."""
    ex = cfg.get("executor")
    if isinstance(ex, dict):
        out = dict(ex)
        if not out.get("bin") and str(out.get("kind", "opencode")) == "opencode":
            legacy = cfg.get("opencode") or {}
            out["bin"] = legacy.get("bin") or "opencode"
            if not out.get("model") and legacy.get("model"):
                out["model"] = legacy["model"]
        return out
    legacy = cfg.get("opencode") or {}
    return {"kind": "opencode", **legacy}


def executor_command(cfg: dict, prompt: str, title: str) -> list[str]:
    """Build the non-interactive command for the configured worker harness."""
    ex = executor_settings(cfg)
    kind = str(ex.get("kind", "opencode")).lower()
    extra = [str(a) for a in (ex.get("extra_args") or [])]
    if kind == "opencode":
        bin_ = str(ex.get("bin") or "opencode")
        cmd = [bin_, "run", "--standalone", "--archived", "--format", "json", "--auto",
               "--title", title]
        if ex.get("model"):
            cmd += ["-m", str(ex["model"])]
        return cmd + extra + [prompt]
    if kind == "claude":
        bin_ = str(ex.get("bin") or "claude")
        return [bin_, "-p", prompt, "--output-format", "json"] + extra
    if kind == "codex":
        bin_ = str(ex.get("bin") or "codex")
        return [bin_, "exec", "--json"] + extra + [prompt]
    if kind == "custom":
        command = ex.get("command")
        if not isinstance(command, list) or not command:
            raise ValueError("executor kind 'custom' requires a non-empty 'command' list")
        return [str(part).replace("{prompt}", prompt).replace("{title}", title)
                for part in command]
    raise ValueError(f"unknown executor kind: {kind}")


def parse_generic_output(stdout: str) -> dict:
    """Tolerant parser for Claude JSON objects and Codex JSON event lines."""
    session, cost, errors = None, 0.0, []
    texts: list[str] = []

    def visit(obj: object) -> None:
        nonlocal session, cost
        if isinstance(obj, dict):
            for key in ("session_id", "sessionId", "sessionID", "thread_id",
                        "conversation_id"):
                if not session and isinstance(obj.get(key), str):
                    session = obj[key]
            for key in ("total_cost_usd", "cost_usd", "cost"):
                val = obj.get(key)
                if isinstance(val, (int, float)):
                    cost += float(val)
            if obj.get("type") in ("error", "turn.failed") or obj.get("is_error"):
                errors.append(str(obj.get("error") or obj.get("result") or obj.get("message") or obj))
            for key in ("result", "text", "message", "content", "output"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    texts.append(val)
                elif isinstance(val, (dict, list)):
                    visit(val)
            for key, val in obj.items():
                if key in ("result", "text", "message", "content", "output"):
                    continue
                if isinstance(val, (dict, list)):
                    visit(val)
        elif isinstance(obj, list):
            for item in obj:
                visit(item)

    stripped = stdout.strip()
    parsed_whole = False
    if stripped:
        try:
            visit(json.loads(stripped))
            parsed_whole = True
        except ValueError:
            pass
    if not parsed_whole:
        for line in stdout.splitlines():
            try:
                visit(json.loads(line))
            except ValueError:
                continue
    unique: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if text not in seen:
            seen.add(text)
            unique.append(text)
    if not unique and stripped and not errors:
        unique.append(stripped)
    return {"session": session, "cost": cost, "text": "\n".join(unique), "errors": errors}


def parse_model_output(stdout: str, kind: str) -> dict:
    if str(kind).lower() == "opencode":
        return parse_run_output(stdout)
    return parse_generic_output(stdout)


def run_executor(cfg: dict, prompt: str, title: str, cwd: str | Path,
                 timeout: int) -> dict:
    ex = executor_settings(cfg)
    kind = str(ex.get("kind", "opencode")).lower()
    try:
        cmd = executor_command(cfg, prompt, title)
    except ValueError as e:
        return {"exit_code": 1, "timed_out": False, "session": None, "cost": 0.0,
                "text": "", "stderr": str(e), "duration": 0}
    started = time.time()
    proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.send_signal(signal.SIGTERM)
        try:
            out, err = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
    parsed = parse_model_output(out or "", kind)
    if parsed["errors"] and not parsed["text"]:
        err = (err or "") + "\n" + "\n".join(parsed["errors"])
    return {"exit_code": proc.returncode, "timed_out": timed_out,
            "session": parsed["session"], "cost": parsed["cost"],
            "text": parsed["text"], "stderr": (err or "")[-4000:],
            "duration": int(time.time() - started)}


def run_model_stage(con: sqlite3.Connection, cfg: dict, project: sqlite3.Row,
                    cycle: sqlite3.Row, stage: str, attempt: int) -> dict:
    if os.environ.get("FACTORY_DRY_RUN") == "1":
        return {"exit_code": 0, "timed_out": False, "session": f"dry-{stage}-{attempt}",
                "cost": 0.0, "text": f"[dry-run] {stage} stage for cycle {cycle['n']}",
                "stderr": "", "duration": 0}

    prompt = render_prompt(con, project, cycle, stage)
    title = f"factory c{cycle['n']} {stage} a{attempt}"
    return run_executor(cfg, prompt, title, project["repo"],
                        cfg["limits"]["stage_timeout_seconds"])


def run_verify(con: sqlite3.Connection, cfg: dict, project: sqlite3.Row,
               cycle: sqlite3.Row) -> dict:
    repo = Path(project["repo"])
    changed = protected_changed(cycle["tests_hash"], cfg["project"].get("protected", []), repo)
    if changed:
        return {"exit_code": 1, "timed_out": False, "session": None, "cost": 0.0,
                "text": "protected test files changed since the cycle opened: "
                        + ", ".join(changed) + ". The builder may add tests but may not "
                        "edit or delete existing ones.",
                "stderr": "", "duration": 0, "outcome": "test-tampered"}
    if os.environ.get("FACTORY_DRY_RUN") == "1" and not cfg["project"].get("test_in_dry_run"):
        return {"exit_code": 0, "timed_out": False, "session": None, "cost": 0.0,
                "text": "[dry-run] tests skipped", "stderr": "", "duration": 0}
    started = time.time()
    try:
        proc = subprocess.run(cfg["project"]["test_command"], cwd=repo, capture_output=True,
                              text=True, timeout=cfg["limits"]["test_timeout_seconds"])
        return {"exit_code": proc.returncode, "timed_out": False, "session": None,
                "cost": 0.0, "text": (proc.stdout or "")[-4000:],
                "stderr": (proc.stderr or "")[-4000:],
                "duration": int(time.time() - started)}
    except subprocess.TimeoutExpired:
        return {"exit_code": 124, "timed_out": True, "session": None, "cost": 0.0,
                "text": "test command timed out", "stderr": "",
                "duration": int(time.time() - started)}


def push_project(project: sqlite3.Row) -> dict:
    repo = Path(project["repo"])
    if not (repo / ".git").exists():
        return {"ok": True, "pushed": False, "reason": "not a git repository"}
    remote = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo,
                            capture_output=True, text=True)
    if remote.returncode != 0:
        return {"ok": True, "pushed": False, "reason": "no origin remote"}
    dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"],
                           cwd=repo, capture_output=True, text=True)
    if dirty.stdout.strip():
        return {"ok": False, "pushed": False,
                "reason": "uncommitted tracked changes in project repo"}
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=repo,
                            capture_output=True, text=True).stdout.strip() or "HEAD"
    try:
        res = subprocess.run(
            ["git", "-c", "credential.helper=!gh auth git-credential", "push",
             "origin", branch], cwd=repo, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return {"ok": False, "pushed": False, "reason": "git push timed out"}
    if res.returncode != 0:
        return {"ok": False, "pushed": False, "branch": branch,
                "reason": (res.stderr or res.stdout).strip()[-500:]}
    return {"ok": True, "pushed": True, "branch": branch,
            "output": (res.stdout or res.stderr).strip()[-500:]}


def run_publish_shadow(con: sqlite3.Connection, project: sqlite3.Row,
                       cycle: sqlite3.Row) -> dict:
    body = [
        f"# Shadow publish receipt — cycle {cycle['n']}",
        "",
        f"- project: {project['slug']} ({project['repo']})",
        f"- feature: {cycle['feature']}",
        f"- would push branch: factory/c{cycle['n']}",
        "- would open PR under the builder App identity",
        "- would require: build, tests, typecheck, SAST, dependency review, secret scanning",
        "- NO push, NO repository creation, NO release in Phase 0",
        "",
        "## Stage receipts",
    ]
    for stage in STAGES[:-1]:
        for r in stage_runs(con, cycle["id"], stage):
            if r["status"] == "done":
                body.append(f"- {stage} run {r['id']}: {r['receipt']}")
    return {"exit_code": 0, "timed_out": False, "session": None, "cost": 0.0,
            "text": "\n".join(body), "stderr": "", "duration": 0}


def write_receipt(cycle: sqlite3.Row, stage: str, attempt: int, result: dict) -> Path:
    d = RUNS_DIR / f"c{cycle['id']}-{stage}-a{attempt}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "receipt.md"
    lines = [
        f"# {stage} receipt — cycle {cycle['n']} attempt {attempt}",
        "",
        f"- time: {utcnow()}",
        f"- exit code: {result.get('exit_code')}",
        f"- timed out: {result.get('timed_out')}",
        f"- duration: {result.get('duration')}s",
        f"- session: {result.get('session')}",
        f"- cost usd: {result.get('cost', 0):.4f}",
    ]
    if result.get("outcome"):
        lines.append(f"- outcome: {result['outcome']}")
    if result.get("text"):
        lines += ["", "## Output", "", result["text"][-6000:]]
    if result.get("stderr"):
        lines += ["", "## Stderr", "", "```", result["stderr"][-3000:], "```"]
    path.write_text("\n".join(lines) + "\n")
    return path


def execute_stage(con: sqlite3.Connection, cfg: dict, project: sqlite3.Row,
                  cycle: sqlite3.Row, stage: str) -> None:
    attempt = attempt_no(con, cycle["id"], stage)
    started = time.time()
    con.execute("INSERT INTO run(cycle_id, stage, attempt, status, started_at, deadline_at, pid) "
                "VALUES(?,?,?,?,?,?,?)",
                (cycle["id"], stage, attempt, "running", utcnow(),
                 started + cfg["limits"]["stage_timeout_seconds"], os.getpid()))
    run_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.commit()

    if stage == "verify":
        result = run_verify(con, cfg, project, cycle)
    elif stage == "publish":
        result = run_publish_shadow(con, project, cycle)
        if lifecycle_cfg(cfg).get("auto_push", True):
            push = push_project(project)
            if push.get("pushed"):
                result["text"] = (result.get("text") or "") + (
                    f"\n\n## Auto-push\n\n- pushed to origin/{push.get('branch')}\n")
            elif not push.get("ok"):
                result["exit_code"] = 1
                result["outcome"] = "push-failed"
                result["text"] = (result.get("text") or "") + (
                    f"\n\n## Auto-push failed\n\n{push.get('reason')}\n")
            else:
                result["text"] = (result.get("text") or "") + (
                    f"\n\n## Auto-push skipped\n\n- {push.get('reason')}\n")
    else:
        result = run_model_stage(con, cfg, project, cycle, stage, attempt)

    ok = (result["exit_code"] == 0 and not result["timed_out"]
          and not result.get("outcome"))
    receipt = write_receipt(cycle, stage, attempt, result)
    output_hash = hashlib.sha256((result.get("text") or "").encode()).hexdigest()[:16]
    con.execute("UPDATE run SET status=?, session_id=?, exit_code=?, outcome=?, cost_usd=?, "
                "output_hash=?, receipt=? WHERE id=?",
                ("done" if ok else "failed", result.get("session"),
                 result["exit_code"], result.get("outcome"), result.get("cost", 0.0),
                 output_hash, str(receipt), run_id))
    log_event(con, f"stage-{stage}-{'done' if ok else 'failed'}", run_id,
              {"attempt": attempt, "exit": result["exit_code"]})
    if ok and stage == "publish":
        con.execute("UPDATE cycle SET status='done', closed_at=? WHERE id=?",
                    (utcnow(), cycle["id"]))
        done = con.execute("SELECT COUNT(*) FROM cycle WHERE project_id=? AND status='done'",
                           (project["id"],)).fetchone()[0]
        lc = lifecycle_cfg(cfg)
        if lc["completion_gate"]:
            every = max(1, lc["completion_review_every_cycles"])
            if done % every == 0:
                meta_set(con, "completion_pending", str(done))
                log_event(con, "completion-review-due", payload={"cycle": done})
        elif done >= int(cfg["limits"].get("max_cycles", 10)):
            if lc["auto_stop"]:
                auto_stop_project(con, cfg, project, "cycle-limit")
            else:
                con.execute("UPDATE project SET status='release-proposed' WHERE id=?",
                            (project["id"],))
                meta_set(con, "release_proposal", f"{done} cycles done at {utcnow()}")
        meta_set(con, "next_due_at", "0")
    elif not ok:
        failures = [r for r in stage_runs(con, cycle["id"], stage) if r["status"] == "failed"]
        same = len({r["output_hash"] for r in failures[-3:]}) == 1 and len(failures) >= 3
        if same:
            con.execute("UPDATE cycle SET status='blocked' WHERE id=?", (cycle["id"],))
            log_event(con, "no-progress-detected", run_id, {"stage": stage})
        elif len(failures) > len(RETRY_BACKOFF):
            con.execute("UPDATE cycle SET status='blocked' WHERE id=?", (cycle["id"],))
        else:
            meta_set(con, "next_due_at", str(int(time.time()) + RETRY_BACKOFF[len(failures) - 1]))
    else:
        meta_set(con, "next_due_at", "0")
        meta_set(con, "last_success_at", utcnow())
    con.commit()


def next_backlog_feature(con: sqlite3.Connection, project_id: int) -> str | None:
    """First unchecked amplified line in backlog.md not already in a cycle."""
    if not BACKLOG_PATH.exists():
        return None
    existing = {r["feature"] for r in con.execute(
        "SELECT feature FROM cycle WHERE project_id=?", (project_id,))}
    for line in BACKLOG_PATH.read_text().splitlines():
        s = line.strip()
        if s.startswith("- [ ] "):
            feature = s[6:].strip()
            if feature and feature not in existing:
                return feature
    return None


def create_cycle(con: sqlite3.Connection, cfg: dict, project: sqlite3.Row,
                 feature: str) -> sqlite3.Row:
    n = con.execute("SELECT COALESCE(MAX(n),0)+1 FROM cycle WHERE project_id=?",
                    (project["id"],)).fetchone()[0]
    tests_hash = protected_manifest(cfg["project"].get("protected", []), Path(project["repo"]))
    cur = con.execute("INSERT INTO cycle(project_id, n, feature, status, tests_hash, opened_at) "
                      "VALUES(?,?,?,?,?,?)",
                      (project["id"], n, feature, "open", tests_hash, utcnow()))
    log_event(con, "cycle-opened", payload={"n": n, "feature": feature})
    con.commit()
    return con.execute("SELECT * FROM cycle WHERE id=?", (cur.lastrowid,)).fetchone()


def lifecycle_cfg(cfg: dict) -> dict:
    lc = cfg.get("lifecycle") or {}
    limits = cfg.get("limits") or {}
    return {
        "auto_ideate": bool(lc.get("auto_ideate", True)),
        "auto_stop": bool(lc.get("auto_stop", True)),
        "auto_start_approved": bool(lc.get("auto_start_approved", True)),
        "auto_push": bool(lc.get("auto_push", True)),
        "ideation_cooldown_seconds": int(lc.get("ideation_cooldown_seconds", 1800)),
        "ideation_timeout_seconds": int(
            lc.get("ideation_timeout_seconds", limits.get("stage_timeout_seconds", 2700))),
        "max_ideation_failures": int(lc.get("max_ideation_failures", 3)),
        "completion_gate": bool(lc.get("completion_gate", True)),
        "completion_review_every_cycles": int(lc.get("completion_review_every_cycles", 1)),
        "completion_timeout_seconds": int(
            lc.get("completion_timeout_seconds", limits.get("stage_timeout_seconds", 2700))),
        "hard_max_cycles": int(lc.get("hard_max_cycles",
                                      int(limits.get("max_cycles", 10)) + 15)),
    }


def project_spent(con: sqlite3.Connection, project_id: int) -> float:
    runs = con.execute(
        "SELECT COALESCE(SUM(cost_usd),0) FROM run r JOIN cycle c "
        "ON r.cycle_id=c.id WHERE c.project_id=?", (project_id,)).fetchone()[0]
    disc = con.execute(
        "SELECT COALESCE(SUM(cost_usd),0) FROM discovery WHERE project_id=?",
        (project_id,)).fetchone()[0]
    return float(runs or 0) + float(disc or 0)


def project_stop_reason(con: sqlite3.Connection, cfg: dict,
                        project: sqlite3.Row) -> str | None:
    lc = lifecycle_cfg(cfg)
    if not lc["auto_stop"]:
        return None
    if project["status"] == "release-proposed":
        return "cycle-limit"
    blocked = con.execute(
        "SELECT COUNT(*) FROM cycle WHERE project_id=? AND status='blocked'",
        (project["id"],)).fetchone()[0]
    if blocked:
        return "blocked"
    done = con.execute(
        "SELECT COUNT(*) FROM cycle WHERE project_id=? AND status='done'",
        (project["id"],)).fetchone()[0]
    max_cycles = int(cfg["limits"].get("max_cycles", 10))
    if lc["completion_gate"]:
        if done >= lc["hard_max_cycles"]:
            return "hard-cycle-limit"
    elif done >= max_cycles:
        return "cycle-limit"
    budget = float(cfg["limits"].get("project_budget_usd", 0) or 0)
    if budget > 0 and project_spent(con, project["id"]) >= budget:
        return "budget-exhausted"
    failures = int(meta_get(con, f"ideation_failures_{project['id']}", "0") or 0)
    if failures >= lc["max_ideation_failures"]:
        return "ideation-exhausted"
    return None


def render_ideate_prompt(con: sqlite3.Connection, project: sqlite3.Row,
                         idea_path: Path) -> str:
    template_path = PROMPTS_DIR / "ideate.md"
    template = template_path.read_text() if template_path.exists() else (
        "Project thesis: {{THESIS}}\nRepository: {{REPO}}\nPrior cycles:\n{{PRIOR}}\n"
        "Research the repository and write one next feature line to {{IDEA_PATH}}.\n"
    )
    prior = []
    for c in con.execute("SELECT n, feature, status FROM cycle WHERE project_id=? "
                         "ORDER BY n", (project["id"],)):
        prior.append(f"- cycle {c['n']} [{c['status']}]: {c['feature']}")
    last = con.execute(
        "SELECT r.receipt FROM run r JOIN cycle c ON r.cycle_id=c.id "
        "WHERE c.project_id=? AND r.stage IN ('review','publish') AND r.status='done' "
        "ORDER BY r.id DESC LIMIT 1", (project["id"],)).fetchone()
    if last and last["receipt"] and Path(last["receipt"]).exists():
        prior.append("\nLatest receipt excerpt:\n" +
                     Path(last["receipt"]).read_text()[:2500])
    return (template
            .replace("{{THESIS}}", project["thesis"] or "")
            .replace("{{REPO}}", project["repo"])
            .replace("{{IDEA_PATH}}", str(idea_path))
            .replace("{{BACKLOG_PATH}}", str(BACKLOG_PATH))
            .replace("{{PRIOR}}", "\n".join(prior) or "(no completed cycles yet)"))


def ideate_feature(con: sqlite3.Connection, cfg: dict,
                   project: sqlite3.Row) -> str | None:
    """Research the repo and append one new feature line to the backlog."""
    lc = lifecycle_cfg(cfg)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    idea_path = STATE_DIR / "next-feature.txt"
    idea_path.unlink(missing_ok=True)
    attempt = con.execute(
        "SELECT COALESCE(MAX(attempt),0)+1 FROM discovery WHERE project_id=?",
        (project["id"],)).fetchone()[0]
    started = utcnow()
    prompt = render_ideate_prompt(con, project, idea_path)
    title = f"factory {project['slug']} ideate a{attempt}"
    result = run_executor(cfg, prompt, title, project["repo"],
                          lc["ideation_timeout_seconds"])
    idea = ""
    err = result.get("stderr") or ""
    if result["exit_code"] == 0 and not result["timed_out"]:
        if idea_path.exists():
            raw = [line.strip() for line in idea_path.read_text(errors="replace").splitlines()
                   if line.strip()]
            if raw:
                first = raw[0]
                first = re.sub(r"^(?:[-*]\s*)?(?:\[[ xX]\]\s*)?", "", first).strip()
                first = first.strip("\"'`").strip()
                first = re.sub(r"\s+", " ", first)
                existing = {r["feature"] for r in con.execute(
                    "SELECT feature FROM cycle WHERE project_id=?", (project["id"],))}
                pending = set()
                if BACKLOG_PATH.exists():
                    pending = {line.strip()[6:].strip() for line in BACKLOG_PATH.read_text().splitlines()
                               if line.strip().startswith("- [ ] ")}
                if 8 <= len(first) <= 300 and first not in existing and first not in pending:
                    idea = first
                else:
                    err = err or "idea rejected (empty, duplicate or out of length bounds)"
        else:
            err = err or "ideation produced no next-feature file"
    else:
        err = err or ("timed out" if result["timed_out"] else
                      f"executor exit {result['exit_code']}")

    if idea:
        BACKLOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        base = BACKLOG_PATH.read_text() if BACKLOG_PATH.exists() else (
            "# Feature backlog\n\nAuto-generated and human-authored queue.\n\n")
        if base and not base.endswith("\n"):
            base += "\n"
        BACKLOG_PATH.write_text(base + f"- [ ] {idea}\n")
        meta_set(con, f"ideation_failures_{project['id']}", "0")
        meta_set(con, "next_due_at", "0")
        meta_set(con, "last_success_at", utcnow())
        log_event(con, "feature-ideated", payload={"idea": idea, "attempt": attempt})
        status = "done"
    else:
        failed = int(meta_get(con, f"ideation_failures_{project['id']}", "0") or 0) + 1
        meta_set(con, f"ideation_failures_{project['id']}", str(failed))
        meta_set(con, "next_due_at",
                 str(int(time.time()) + lc["ideation_cooldown_seconds"]))
        log_event(con, "ideation-failed",
                  payload={"attempt": attempt, "error": err[:500], "failures": failed})
        status = "failed"

    d = RUNS_DIR / f"ideation-p{project['id']}-a{attempt}"
    d.mkdir(parents=True, exist_ok=True)
    receipt = d / "receipt.md"
    lines = [
        f"# ideation receipt — attempt {attempt}", "",
        f"- time: {utcnow()}",
        f"- status: {status}",
        f"- exit code: {result['exit_code']}",
        f"- timed out: {result['timed_out']}",
        f"- session: {result['session']}",
        f"- cost usd: {result.get('cost', 0):.4f}",
        f"- idea: {idea or '—'}",
    ]
    if err:
        lines += [f"- error: {err[:1000]}"]
    if result.get("text"):
        lines += ["", "## Output", "", result["text"][-4000:]]
    receipt.write_text("\n".join(lines) + "\n")
    con.execute(
        "INSERT INTO discovery(project_id, attempt, status, session_id, cost_usd, "
        "receipt, idea, error, started_at, finished_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (project["id"], attempt, status, result.get("session"),
         result.get("cost", 0.0), str(receipt), idea or None,
         (err or None), started, utcnow()))
    idea_path.unlink(missing_ok=True)
    con.commit()
    return idea or None


def render_completion_prompt(con: sqlite3.Connection, project: sqlite3.Row,
                             out_path: Path, cycle_n: int) -> str:
    template_path = PROMPTS_DIR / "complete.md"
    template = template_path.read_text() if template_path.exists() else (
        "Project thesis: {{THESIS}}\nRepository: {{REPO}}\nPrior cycles:\n{{PRIOR}}\n"
        "Decide whether the project is done and write JSON to {{OUT_PATH}}.\n"
    )
    prior = []
    for c in con.execute("SELECT n, feature, status FROM cycle WHERE project_id=? "
                         "ORDER BY n", (project["id"],)):
        prior.append(f"- cycle {c['n']} [{c['status']}]: {c['feature']}")
    last = con.execute(
        "SELECT r.receipt FROM run r JOIN cycle c ON r.cycle_id=c.id "
        "WHERE c.project_id=? AND r.stage IN ('review','publish') AND r.status='done' "
        "ORDER BY r.id DESC LIMIT 1", (project["id"],)).fetchone()
    if last and last["receipt"] and Path(last["receipt"]).exists():
        prior.append("\nLatest receipt excerpt:\n" +
                     Path(last["receipt"]).read_text()[:2500])
    return (template
            .replace("{{THESIS}}", project["thesis"] or "")
            .replace("{{REPO}}", project["repo"])
            .replace("{{CYCLE_N}}", str(cycle_n))
            .replace("{{OUT_PATH}}", str(out_path))
            .replace("{{BACKLOG_PATH}}", str(BACKLOG_PATH))
            .replace("{{PRIOR}}", "\n".join(prior) or "(no completed cycles yet)"))


def completion_review(con: sqlite3.Connection, cfg: dict, project: sqlite3.Row,
                      cycle_n: int) -> str | None:
    """Ask the executor whether the project is done; return done/continue/None."""
    lc = lifecycle_cfg(cfg)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    out_path = STATE_DIR / "completion.json"
    out_path.unlink(missing_ok=True)
    attempt = con.execute(
        "SELECT COALESCE(MAX(attempt),0)+1 FROM completion WHERE project_id=?",
        (project["id"],)).fetchone()[0]
    started = utcnow()
    prompt = render_completion_prompt(con, project, out_path, cycle_n)
    title = f"factory {project['slug']} completion a{attempt}"
    result = run_executor(cfg, prompt, title, project["repo"],
                          lc["completion_timeout_seconds"])
    decision = None
    summary = ""
    gaps: list = []
    err = result.get("stderr") or ""
    if result["exit_code"] == 0 and not result["timed_out"]:
        if out_path.exists():
            raw = out_path.read_text(errors="replace").strip()
            if raw.startswith("```"):
                lines = raw.splitlines()
                if len(lines) >= 2 and lines[-1].strip().startswith("```"):
                    raw = "\n".join(lines[1:-1]).strip()
            try:
                data = json.loads(raw)
            except ValueError as e:
                err = err or f"invalid completion JSON: {e}"
                data = None
            if isinstance(data, dict):
                cand = str(data.get("decision", "")).strip().lower()
                if cand in ("done", "continue"):
                    decision = cand
                    summary = str(data.get("summary", ""))[:1000]
                    g = data.get("remaining_gaps", [])
                    gaps = g if isinstance(g, list) else [str(g)]
                else:
                    err = err or f"invalid completion decision: {cand!r}"
            elif data is not None:
                err = err or "completion JSON must be an object"
        else:
            err = err or "completion review wrote no completion file"
    else:
        err = err or ("timed out" if result["timed_out"] else
                      f"executor exit {result['exit_code']}")

    status = "done" if decision else "failed"
    meta_set(con, "completion_pending", "")
    if decision:
        meta_set(con, "last_success_at", utcnow())
        log_event(con, f"completion-{decision}",
                  payload={"cycle": cycle_n, "summary": summary, "gaps": gaps})
    else:
        log_event(con, "completion-review-failed",
                  payload={"cycle": cycle_n, "error": err[:500]})

    d = RUNS_DIR / f"completion-p{project['id']}-a{attempt}"
    d.mkdir(parents=True, exist_ok=True)
    receipt = d / "receipt.md"
    lines = [
        f"# completion review receipt — attempt {attempt}", "",
        f"- time: {utcnow()}",
        f"- cycle: {cycle_n}",
        f"- status: {status}",
        f"- decision: {decision or '—'}",
        f"- summary: {summary or '—'}",
        f"- exit code: {result['exit_code']}",
        f"- timed out: {result['timed_out']}",
        f"- session: {result['session']}",
        f"- cost usd: {result.get('cost', 0):.4f}",
    ]
    if gaps:
        lines += ["", "## Remaining gaps", ""] + [f"- {g}" for g in gaps]
    if err:
        lines += ["", "## Error", "", err[:1500]]
    if result.get("text"):
        lines += ["", "## Output", "", result["text"][-4000:]]
    receipt.write_text("\n".join(lines) + "\n")
    con.execute(
        "INSERT INTO completion(project_id, attempt, cycle_n, status, decision, "
        "summary, gaps, session_id, cost_usd, receipt, error, started_at, finished_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (project["id"], attempt, cycle_n, status, decision, summary,
         json.dumps(gaps), result.get("session"), result.get("cost", 0.0),
         str(receipt), err or None, started, utcnow()))
    out_path.unlink(missing_ok=True)
    con.commit()
    return decision


def queue_next_candidate(con: sqlite3.Connection) -> str | None:
    """Ensure the best next ranked candidate has an evidence packet ready."""
    ensure_candidate_schema(con)
    existing = con.execute(
        "SELECT slug FROM candidate WHERE status IN ('packet-ready','approved') "
        "ORDER BY CASE status WHEN 'approved' THEN 0 ELSE 1 END, total DESC, "
        "adoption DESC, slug LIMIT 1").fetchone()
    if existing:
        meta_set(con, "pending_next_candidate", existing["slug"])
        con.commit()
        return existing["slug"]
    row = con.execute(
        "SELECT slug FROM candidate WHERE status='ranked' "
        "ORDER BY total DESC, adoption DESC, slug LIMIT 1").fetchone()
    if not row:
        log_event(con, "no-next-candidate", payload={})
        con.commit()
        return None
    try:
        write_evidence_packet(con, row["slug"])
    except (OSError, ValueError) as e:
        log_event(con, "next-candidate-prepare-failed",
                  payload={"slug": row["slug"], "error": str(e)})
        con.commit()
        return None
    meta_set(con, "pending_next_candidate", row["slug"])
    log_event(con, "candidate-queued", payload={"slug": row["slug"]})
    con.commit()
    return row["slug"]


def stop_reason_detail(con: sqlite3.Connection, cfg: dict, project: sqlite3.Row,
                       reason: str) -> tuple[str, str]:
    cycles_done = con.execute(
        "SELECT COUNT(*) FROM cycle WHERE project_id=? AND status='done'",
        (project["id"],)).fetchone()[0]
    limits = cfg.get("limits") or {}
    lc = lifecycle_cfg(cfg)
    if reason == "agent-done":
        detail = "agent completion review decided the project is done"
        comp = con.execute(
            "SELECT summary FROM completion WHERE project_id=? AND decision='done' "
            "ORDER BY id DESC LIMIT 1", (project["id"],)).fetchone()
        if comp and comp["summary"]:
            detail += f": {comp['summary']}"
    elif reason == "cycle-limit":
        detail = f"reached max_cycles ({limits.get('max_cycles', 10)})"
    elif reason == "hard-cycle-limit":
        detail = f"reached hard_max_cycles safety ceiling ({lc['hard_max_cycles']})"
    elif reason == "budget-exhausted":
        detail = (f"spend ${project_spent(con, project['id']):.2f} reached budget "
                  f"${float(limits.get('project_budget_usd', 0) or 0):.2f}")
    elif reason == "blocked":
        detail = "a cycle hit the retry/no-progress limit"
    elif reason == "ideation-exhausted":
        detail = "repeated ideation failures produced no next feature"
    else:
        detail = reason
    return str(cycles_done), detail


def auto_stop_project(con: sqlite3.Connection, cfg: dict, project: sqlite3.Row,
                      reason: str) -> str | None:
    now = utcnow()
    con.execute("UPDATE project SET status='archived', archive_reason=?, completed_at=? "
                "WHERE id=?", (reason, now, project["id"]))
    log_event(con, "project-auto-stopped",
              payload={"slug": project["slug"], "reason": reason})
    meta_set(con, "next_due_at", "0")
    nxt = queue_next_candidate(con)
    con.commit()
    cycles, detail = stop_reason_detail(con, cfg, project, reason)
    if nxt:
        next_msg = (f" Next candidate '{nxt}' is packet-ready for human approval: "
                    f"factory approve {nxt} --by \"Name\" --github public.")
    else:
        next_msg = " No ranked candidate ready; run factory scan/rank."
    msg = (f"{project['slug']} stopped after {cycles} cycles: {reason} ({detail})."
           f"{next_msg}")
    notify(con, cfg, f"Factory stopped: {project['slug']} ({reason})", msg,
           {"project": project["slug"], "reason": reason, "cycles": int(cycles),
            "next_candidate": nxt})
    con.commit()
    return nxt


def cmd_tick(args: argparse.Namespace) -> int:
    cfg = load_config()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another instance holds the lock, skipping")
        return 0
    con = connect()
    ensure_candidate_schema(con)
    meta_set(con, "last_tick_at", utcnow())
    con.commit()
    if PAUSE_PATH.exists():
        print("paused")
        return 0
    due = float(meta_get(con, "next_due_at", "0") or 0)
    if due > time.time():
        print(f"backoff until {datetime.fromtimestamp(due, timezone.utc).isoformat(timespec='seconds')}")
        return 0
    lc = lifecycle_cfg(cfg)
    project = active_project(con)
    if not project:
        approved = con.execute(
            "SELECT * FROM candidate WHERE status='approved' "
            "ORDER BY total DESC, adoption DESC, slug LIMIT 1").fetchone()
        if approved and lc["auto_start_approved"]:
            gh = approved["github_visibility"] if "github_visibility" in approved.keys() else None
            rc = cmd_new_project(argparse.Namespace(
                slug=None, repo=None, thesis="", candidate=approved["slug"],
                github=gh or None))
            if rc != 0:
                log_event(con, "auto-start-failed", payload={"slug": approved["slug"]})
                con.commit()
                print("auto-start failed; human inspection needed")
                return 0
            log_event(con, "project-auto-started", payload={"slug": approved["slug"]})
            con.commit()
            print(f"started approved project {approved['slug']}; awaiting next tick")
            return 0
        nxt = queue_next_candidate(con)
        if nxt:
            print(f"no active project; next candidate '{nxt}' has an evidence packet ready — "
                  f"human must run: factory approve {nxt} --by \"Name\"")
        else:
            print("no active project and no ranked candidate; run factory scan/rank")
        return 0
    if lc["auto_stop"]:
        reason = project_stop_reason(con, cfg, project)
        if reason:
            nxt = auto_stop_project(con, cfg, project, reason)
            msg = f"project {project['slug']} auto-stopped ({reason})"
            if nxt:
                msg += f"; next candidate '{nxt}' packet-ready for human approval"
            print(msg)
            return 0
    if project["status"] != "active":
        print("project is release-proposed; a human must confirm-release or archive it")
        return 0
    pending = meta_get(con, "completion_pending")
    if lc["completion_gate"] and pending and not open_cycle(con, project["id"]):
        try:
            pending_cycle = int(float(pending))
        except ValueError:
            pending_cycle = 0
        decision = completion_review(con, cfg, project, pending_cycle)
        if decision == "done":
            nxt = auto_stop_project(con, cfg, project, "agent-done")
            print(f"project {project['slug']} auto-stopped (agent-done)"
                  + (f"; next candidate '{nxt}' packet-ready for human approval"
                     if nxt else ""))
            return 0
        if decision == "continue":
            print("completion review: continue; next tick resumes cycle discovery")
            return 0
        print("completion review failed; continuing normal loop")
        return 0
    cycle = open_cycle(con, project["id"])
    if not cycle:
        feature = next_backlog_feature(con, project["id"])
        ideated = False
        if not feature:
            if lc["auto_ideate"]:
                if os.environ.get("FACTORY_DRY_RUN") == "1":
                    print("[dry-run] no backlog feature; ideation skipped")
                    return 0
                feature = ideate_feature(con, cfg, project)
                ideated = bool(feature)
                if not feature:
                    fails = int(meta_get(con, f"ideation_failures_{project['id']}", "0") or 0)
                    if fails >= lc["max_ideation_failures"] and lc["auto_stop"]:
                        nxt = auto_stop_project(con, cfg, project, "ideation-exhausted")
                        print(f"project {project['slug']} auto-stopped (ideation-exhausted)"
                              + (f"; next candidate '{nxt}' packet-ready for human approval"
                                 if nxt else ""))
                    else:
                        print("no open cycle; ideation produced no feature "
                              f"(retry after {lc['ideation_cooldown_seconds']}s)")
                    return 0
            else:
                print("no open cycle and backlog is empty; add features or enable [lifecycle] auto_ideate")
                return 0
        cycle = create_cycle(con, cfg, project, feature)
        print(f"opened cycle {cycle['n']}: {feature}")
        if ideated:
            return 0
    last = last_run(con, cycle["id"])
    if last and last["status"] == "running":
        alive = bool(last["pid"]) and Path(f"/proc/{last['pid']}").exists()
        if not alive:
            con.execute("UPDATE run SET status='failed', outcome='orphaned' WHERE id=?",
                        (last["id"],))
            log_event(con, "orphaned-run-reaped", last["id"], {"pid": last["pid"]})
            con.commit()
        elif (last["deadline_at"] or 0) > time.time():
            print(f"run {last['id']} still within its deadline; not overlapping")
            return 0
        else:
            con.execute("UPDATE run SET status='failed', outcome='timeout' WHERE id=?",
                        (last["id"],))
            log_event(con, "stale-run-reaped", last["id"], {})
            con.commit()
    stage = next_stage(con, cycle["id"])
    if not stage:
        print("cycle has no next stage; opening a new cycle is a human step")
        return 0
    execute_stage(con, cfg, project, cycle, stage)
    print(f"cycle {cycle['n']} stage {stage} finished")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    con = connect()
    con.executescript(SCHEMA)
    con.commit()
    for d in (RUNS_DIR,):
        d.mkdir(parents=True, exist_ok=True)
    print(f"journal at {DB_PATH}")
    return 0


def selection_thresholds() -> dict:
    cfg = load_config().get("selection", {})
    return {"min_total": float(cfg.get("min_total", 70)),
            "min_adoption": float(cfg.get("min_adoption", 24)),
            "hype_cap": float(cfg.get("hype_cap", 49))}


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "candidate"


def extract_report_profile(text: str, name: str) -> str:
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.startswith("### ") and name.lower() in line.lower()), None)
    if start is None:
        return ""
    out = []
    for line in lines[start:]:
        if out and (line.startswith("### ") or line.startswith("## ")):
            break
        out.append(line)
    return "\n".join(out).strip()


def parse_report_candidates(report_path: str) -> list[dict]:
    path = Path(report_path).resolve()
    text = path.read_text()
    lines = text.splitlines()
    hi = next((i for i, line in enumerate(lines)
               if line.strip().startswith("| Rank | Idea |")), None)
    if hi is None:
        raise ValueError("no scored top-10 table found in report")
    cols = [c.strip() for c in lines[hi].strip().strip("|").split("|")]
    cid_map = {"C1": "demo", "C2": "distribution", "C3": "category_wedge",
               "C4": "repeat_loop", "C8": "factory_speed", "C5": "star_to_use",
               "C6": "verification", "C7": "contributors"}
    items = []
    for line in lines[hi + 2:]:
        if not line.strip().startswith("|"):
            break
        vals = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(vals) != len(cols):
            continue
        row = dict(zip(cols, vals))
        name, sep, pitch = row.get("Idea", "").partition(" — ")
        if not sep:
            name, pitch = name, ""
        name, pitch = name.strip(), pitch.strip()
        scores = {}
        for cid, key in cid_map.items():
            try:
                scores[key] = float(row.get(cid, "0").replace("*", ""))
            except ValueError:
                scores[key] = 0.0
        verdict = row.get("Verdict", "")
        vl = verdict.lower()
        gates = {
            "G1_factory_feasible": True,
            "G2_wedge": not ("g2" in vl and "fail" in vl),
            "G3_independent_demand": not ("g3" in vl and "weak" in vl),
            "G4_organic": True,
        }
        items.append({
            "slug": slugify(name), "name": name, "pitch": pitch,
            "profile": extract_report_profile(text, name), "target_user": "",
            "demand_evidence": "[]", "competitors": "[]", "wedge": "",
            "distribution": "", "mvp": "", "risks": "[]", "falsification": "[]",
            "sources": json.dumps([str(path)]), "scores": json.dumps(scores),
            "gates": json.dumps(gates),
            "hype_cap": 1 if "cap" in row.get("Total", "").lower() else 0,
            "report_path": str(path), "verdict": verdict, "status": "scanned",
        })
    return items


def load_candidate_feed(feed_path: str) -> list[dict]:
    data = json.loads(Path(feed_path).read_text())
    raw = data.get("candidates", data) if isinstance(data, dict) else data
    if not isinstance(raw, list):
        raise ValueError("feed must be a list or {'candidates': [...]}")
    required = set(STAR_CRITERIA) | set(ADOPTION_CRITERIA)
    items = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("candidate entry must be an object")
        name = str(item.get("name") or item.get("slug") or "").strip()
        slug = str(item.get("slug") or slugify(name)).strip()
        if not name or not slug:
            raise ValueError("candidate requires name/slug")
        scores = item.get("scores") or {}
        missing = sorted(required - set(scores))
        if missing:
            raise ValueError(f"{slug}: missing scores {missing}")
        gates = item.get("gates") or {}
        as_json = lambda v, default: json.dumps(default if v is None else v)
        items.append({
            "slug": slug, "name": name, "pitch": str(item.get("pitch", "")),
            "profile": "", "target_user": str(item.get("target_user", "")),
            "demand_evidence": as_json(item.get("demand_evidence"), []),
            "competitors": as_json(item.get("competitors"), []),
            "wedge": str(item.get("wedge", "")),
            "distribution": str(item.get("distribution", "")),
            "mvp": str(item.get("mvp", "")),
            "risks": as_json(item.get("risks"), []),
            "falsification": as_json(item.get("falsification"), []),
            "sources": as_json(item.get("sources"), []),
            "scores": json.dumps(scores),
            "gates": json.dumps({k: bool(gates.get(k, False)) for k in GATE_KEYS}),
            "hype_cap": 1 if item.get("hype_cap") else 0,
            "report_path": str(item.get("report_path", "")),
            "verdict": str(item.get("verdict", "")), "status": "scanned",
        })
    return items


def upsert_candidate(con: sqlite3.Connection, c: dict) -> bool:
    fields = ["name", "pitch", "profile", "target_user", "demand_evidence",
              "competitors", "wedge", "distribution", "mvp", "risks",
              "falsification", "sources", "scores", "gates", "hype_cap",
              "report_path", "verdict"]
    now = utcnow()
    row = con.execute("SELECT id,status FROM candidate WHERE slug=?",
                      (c["slug"],)).fetchone()
    if row:
        if row["status"] in ("approved", "project-created"):
            con.execute("UPDATE candidate SET updated_at=? WHERE id=?",
                        (now, row["id"]))
            return False
        con.execute(
            "UPDATE candidate SET " + ", ".join(f + "=?" for f in fields) +
            ", status='scanned', updated_at=? WHERE id=?",
            (*[c.get(f) for f in fields], now, row["id"]))
        return True
    con.execute(
        "INSERT INTO candidate(slug," + ",".join(fields) +
        ",status,created_at,updated_at) VALUES(?" + ",?" * len(fields) +
        ",'scanned',?,?)",
        (c["slug"], *[c.get(f) for f in fields], now, now))
    return True


def score_candidate(c: sqlite3.Row, thresholds: dict) -> tuple[float, float, str, bool]:
    scores = json.loads(c["scores"] or "{}")
    gates = json.loads(c["gates"] or "{}")
    weights = {**STAR_CRITERIA, **ADOPTION_CRITERIA}
    star = sum(float(scores.get(k, 0) or 0) for k in STAR_CRITERIA)
    adoption = sum(float(scores.get(k, 0) or 0) for k in ADOPTION_CRITERIA)
    raw_total = star + adoption
    total = raw_total
    gate_fail = [g for g in GATE_KEYS if not gates.get(g, False)]
    floor_fail = [k for k, w in weights.items()
                  if float(scores.get(k, 0) or 0) < w / 2]
    capped = False
    if c["hype_cap"]:
        capped = raw_total > thresholds["hype_cap"]
        total = min(total, thresholds["hype_cap"])
    reasons = []
    if gate_fail:
        reasons.append("failed gates: " + ", ".join(gate_fail))
    if floor_fail:
        reasons.append("below half-weight floor: " + ", ".join(floor_fail))
    if total < thresholds["min_total"]:
        reasons.append(f"total {total:g} < {thresholds['min_total']:g}")
    if adoption < thresholds["min_adoption"]:
        reasons.append(f"adoption {adoption:g} < {thresholds['min_adoption']:g}")
    if capped:
        reasons.append(f"hype cap applied ({raw_total:g} -> {total:g})")
    detail = {"scores": scores, "star": star, "adoption": adoption,
              "raw_total": raw_total, "total": total, "gates": gates,
              "gate_failures": gate_fail, "floor_failures": floor_fail,
              "capped": capped, "eligible": not reasons, "reasons": reasons,
              "weights": weights}
    return total, adoption, json.dumps(detail), not reasons


def render_value(value: str | None) -> str:
    if not value:
        return "—"
    try:
        v = json.loads(value)
    except (ValueError, TypeError):
        return str(value)
    if isinstance(v, list):
        return "\n".join(f"- {x}" for x in v) if v else "—"
    if isinstance(v, dict):
        return "\n".join(f"- {k}: {val}" for k, val in v.items()) if v else "—"
    return str(v)


def ensure_candidate_schema(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)
    cols = {row[1] for row in con.execute("PRAGMA table_info(candidate)")}
    if "verdict" not in cols:
        con.execute("ALTER TABLE candidate ADD COLUMN verdict TEXT")
    if "github_visibility" not in cols:
        con.execute("ALTER TABLE candidate ADD COLUMN github_visibility TEXT")


def cmd_scan(args: argparse.Namespace) -> int:
    con = connect()
    ensure_candidate_schema(con)
    try:
        if args.report:
            items = parse_report_candidates(args.report)
            source = args.report
        else:
            items = load_candidate_feed(args.json)
            source = args.json
    except (OSError, ValueError, json.JSONDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    n = sum(1 for c in items if upsert_candidate(con, c))
    log_event(con, "candidates-scanned", payload={"count": n, "source": str(source)})
    con.commit()
    print(f"imported {n} candidate(s) from {source}")
    return 0


def cmd_rank(args: argparse.Namespace) -> int:
    thresholds = selection_thresholds()
    con = connect()
    ensure_candidate_schema(con)
    rows = con.execute("SELECT * FROM candidate ORDER BY id").fetchall()
    if not rows:
        print("no candidates; run 'factory scan --report <path>' or '--json <path>'")
        return 0
    scored = []
    for row in rows:
        total, adoption, detail, eligible = score_candidate(row, thresholds)
        status = "ranked" if eligible else "parked"
        con.execute("UPDATE candidate SET total=?, adoption=?, score_detail=?, "
                    "status=?, ranked_at=?, updated_at=? WHERE id=?",
                    (total, adoption, detail, status, utcnow(), utcnow(), row["id"]))
        scored.append((total, adoption, row["slug"], row["name"], status))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    log_event(con, "candidates-ranked", payload={"count": len(scored)})
    con.commit()
    print(f"{'#':>2}  {'slug':<24} {'total':>5} {'adopt':>5}  status")
    for i, (total, adoption, slug, _name, status) in enumerate(scored, 1):
        print(f"{i:>2}  {slug:<24} {total:>5g} {adoption:>5g}  {status}")
    return 0


def write_evidence_packet(con: sqlite3.Connection, slug: str) -> tuple[Path, str, sqlite3.Row]:
    ensure_candidate_schema(con)
    row = con.execute("SELECT * FROM candidate WHERE slug=?", (slug,)).fetchone()
    if not row:
        raise ValueError(f"unknown candidate {slug}")
    if row["score_detail"] is None:
        raise ValueError("run 'factory rank' before generating an evidence packet")
    detail = json.loads(row["score_detail"])
    scores = detail.get("scores", {})
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    out = EVIDENCE_DIR / f"{row['slug']}.md"
    lines = [
        f"# Evidence packet — {row['name']}", "",
        f"- Slug: `{row['slug']}`",
        f"- Status: {row['status']}",
        f"- Verdict: {row['verdict'] or '—'}",
        f"- Score: {row['total']:g}/100 "
        f"(star growth {detail.get('star', 0):g}/65, adoption {row['adoption']:g}/35)",
        f"- Eligible for human go: {'yes' if detail.get('eligible') else 'no'}",
    ]
    if detail.get("reasons"):
        lines.append("- Reasons: " + "; ".join(detail["reasons"]))
    if row["report_path"]:
        lines.append(f"- Research report: {row['report_path']}")
    lines += ["", "## Score breakdown", "",
              "| Criterion | Weight | Score |", "|---|---:|---:|"]
    for key, weight in {**STAR_CRITERIA, **ADOPTION_CRITERIA}.items():
        lines.append(f"| {key} | {weight} | {scores.get(key, 0):g} |")
    lines += ["", "## Pitch", "", row["pitch"] or "—", ""]
    if row["target_user"]:
        lines += ["## Target user", "", row["target_user"], ""]
    for label, col in [("Demand evidence", "demand_evidence"),
                       ("Competitors and gaps", "competitors"),
                       ("Wedge", "wedge"), ("Distribution", "distribution"),
                       ("MVP", "mvp"), ("Risks", "risks"),
                       ("Falsification criteria", "falsification"),
                       ("Sources", "sources")]:
        if row[col]:
            lines += [f"## {label}", "", render_value(row[col]), ""]
    if row["profile"]:
        lines += ["## Research report profile", "", row["profile"], ""]
    lines += [
        "## Human go / no-go", "",
        "Only a human may approve a new project or public repository. Review the "
        "evidence and falsification criteria above. To approve, run:", "",
        f"```bash\nfactory approve {row['slug']} --by \"Your Name\"\n```", "",
        "If the packet is insufficient, stop; parked candidates are not eligible "
        "for project creation.", "",
    ]
    out.write_text("\n".join(lines))
    new_status = "packet-ready" if (row["status"] == "ranked" and detail.get("eligible")) else row["status"]
    con.execute("UPDATE candidate SET evidence_path=?, status=?, updated_at=? WHERE id=?",
                (str(out), new_status, utcnow(), row["id"]))
    log_event(con, "candidate-evidence", payload={"slug": row["slug"], "path": str(out)})
    return out, new_status, row


def cmd_evidence(args: argparse.Namespace) -> int:
    con = connect()
    ensure_candidate_schema(con)
    try:
        out, new_status, _row = write_evidence_packet(con, args.slug)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    con.commit()
    print(f"evidence packet for {args.slug} written to {out} [{new_status}]")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    if not args.by.strip():
        print("error: --by requires a human name", file=sys.stderr)
        return 1
    con = connect()
    ensure_candidate_schema(con)
    row = con.execute("SELECT * FROM candidate WHERE slug=?",
                      (args.slug,)).fetchone()
    if not row:
        print(f"error: unknown candidate {args.slug}", file=sys.stderr)
        return 1
    if row["status"] != "packet-ready":
        print(f"error: candidate {args.slug} is {row['status']}; must be packet-ready "
              "(run 'factory evidence <slug>') and approved by a human", file=sys.stderr)
        return 1
    if not row["evidence_path"] or not Path(row["evidence_path"]).exists():
        print(f"error: evidence packet missing for {args.slug}; run 'factory evidence {args.slug}'",
              file=sys.stderr)
        return 1
    now = utcnow()
    github_visibility = getattr(args, "github", None)
    con.execute("UPDATE candidate SET status='approved', approved_by=?, "
                "approved_at=?, github_visibility=?, updated_at=? WHERE id=?",
                (args.by.strip(), now, github_visibility, now, row["id"]))
    log_event(con, "candidate-approved",
              payload={"slug": args.slug, "approved_by": args.by.strip(),
                       "github": github_visibility})
    con.commit()
    print(f"candidate {args.slug} approved by {args.by.strip()} on {now}")
    return 0


def cmd_new_project(args: argparse.Namespace) -> int:
    con = connect()
    ensure_candidate_schema(con)
    if active_project(con):
        print("error: an active project already exists; archive it first", file=sys.stderr)
        return 1
    candidate = None
    if args.candidate:
        candidate = con.execute("SELECT * FROM candidate WHERE slug=?",
                                (args.candidate,)).fetchone()
        if not candidate:
            print(f"error: unknown candidate {args.candidate}", file=sys.stderr)
            return 1
        if candidate["status"] != "approved":
            print(f"error: candidate {args.candidate} is not approved (status {candidate['status']}); "
                  "a human must run 'factory approve <slug> --by <name>' first",
                  file=sys.stderr)
            return 1
    slug = args.slug or (candidate["slug"] if candidate else None)
    if not slug:
        print("error: --slug required (or use --candidate)", file=sys.stderr)
        return 1
    if args.repo:
        repo = Path(args.repo).resolve()
    elif candidate:
        repo = (PROJECTS_DIR / slug).resolve()
    else:
        print("error: --repo required (or use --candidate)", file=sys.stderr)
        return 1
    if not (repo / ".git").exists():
        if candidate and (not repo.exists() or (repo.is_dir() and not any(repo.iterdir()))):
            repo.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            readme = [f"# {candidate['name']}", "", candidate["pitch"] or "", ""]
            if candidate["mvp"]:
                readme += ["## MVP", "", candidate["mvp"], ""]
            if candidate["falsification"]:
                readme += ["## Falsification criteria", "",
                           render_value(candidate["falsification"]), ""]
            readme += ["## Evidence", "",
                       f"- Evidence packet: {candidate['evidence_path'] or '—'}",
                       f"- Research report: {candidate['report_path'] or '—'}", ""]
            (repo / "README.md").write_text("\n".join(readme))
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=Factory",
                            "-c", "user.email=factory@localhost", "commit", "-qm",
                            "Initial commit"], cwd=repo, check=True)
        else:
            print(f"error: {repo} is not a git repository", file=sys.stderr)
            return 1
    thesis = args.thesis or (candidate["pitch"] if candidate else "")
    github_visibility = args.github or (
        candidate["github_visibility"] if candidate and "github_visibility" in candidate.keys() else None)
    if github_visibility:
        who = subprocess.run(["gh", "api", "user", "--jq", ".login"],
                             capture_output=True, text=True)
        if who.returncode != 0 or not who.stdout.strip():
            print(f"error: gh auth lookup failed: {who.stderr.strip()}",
                  file=sys.stderr)
            return 1
        owner = who.stdout.strip()
        create = ["gh", "repo", "create", f"{owner}/{slug}", f"--{github_visibility}"]
        if thesis:
            create += ["--description", thesis[:300]]
        res = subprocess.run(create, capture_output=True, text=True)
        if res.returncode != 0:
            print(f"error: gh repo create failed: {res.stderr.strip()}",
                  file=sys.stderr)
            return 1
        url = f"https://github.com/{owner}/{slug}.git"
        has_origin = subprocess.run(["git", "remote", "get-url", "origin"],
                                    cwd=repo, capture_output=True).returncode == 0
        remote_cmd = ["git", "remote", "set-url" if has_origin else "remote", "origin", url]
        if has_origin:
            remote_cmd = ["git", "remote", "set-url", "origin", url]
        else:
            remote_cmd = ["git", "remote", "add", "origin", url]
        subprocess.run(remote_cmd, cwd=repo, check=True)
        branch = subprocess.run(["git", "branch", "--show-current"], cwd=repo,
                                capture_output=True, text=True).stdout.strip()
        if branch == "master":
            subprocess.run(["git", "branch", "-m", "main"], cwd=repo, check=True)
            branch = "main"
        push = subprocess.run(
            ["git", "-c", "credential.helper=!gh auth git-credential", "push",
             "-u", "origin", branch],
            cwd=repo, capture_output=True, text=True)
        if push.returncode != 0:
            print(f"error: git push failed: {push.stderr.strip()}", file=sys.stderr)
            return 1
    con.execute("INSERT INTO project(slug, repo, thesis, status, created_at) VALUES(?,?,?,?,?)",
                (slug, str(repo), thesis, "active", utcnow()))
    log_event(con, "project-created",
              payload={"slug": slug, "repo": str(repo),
                       "candidate": args.candidate or None})
    if candidate:
        con.execute("UPDATE candidate SET status='project-created', updated_at=? WHERE id=?",
                    (utcnow(), candidate["id"]))
    con.commit()
    print(f"project {slug} active on {repo}")
    return 0


def cmd_new_cycle(args: argparse.Namespace) -> int:
    cfg = load_config()
    con = connect()
    con.executescript(SCHEMA)
    project = active_project(con)
    if not project:
        print("error: no active project", file=sys.stderr)
        return 1
    if open_cycle(con, project["id"]):
        print("error: a cycle is already open", file=sys.stderr)
        return 1
    cycle = create_cycle(con, cfg, project, args.feature)
    print(f"cycle {cycle['n']} open: {args.feature}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    con = connect()
    con.executescript(SCHEMA)
    project = active_project(con)
    print(f"paused: {PAUSE_PATH.exists()}")
    if not project:
        print("no active project")
        return 0
    print(f"project: {project['slug']} [{project['status']}] {project['repo']}")
    if project["thesis"]:
        print(f"thesis: {project['thesis']}")
    cycle = open_cycle(con, project["id"])
    if cycle:
        print(f"cycle {cycle['n']} [{cycle['status']}]: {cycle['feature']}")
        for r in con.execute("SELECT * FROM run WHERE cycle_id=? ORDER BY id",
                             (cycle["id"],)):
            print(f"  run {r['id']:>3} {r['stage']:<8} a{r['attempt']} {r['status']:<7} "
                  f"exit={r['exit_code']} cost=${r['cost_usd'] or 0:.3f}")
    done = con.execute("SELECT COUNT(*) FROM cycle WHERE project_id=? AND status='done'",
                       (project["id"],)).fetchone()[0]
    cfg = load_config()
    max_cycles = int((cfg.get("limits") or {}).get("max_cycles", 10))
    spent = project_spent(con, project["id"])
    print(f"cycles done: {done}/{max_cycles}  spent: ${spent:.2f}")
    fails = meta_get(con, f"ideation_failures_{project['id']}", "0")
    print(f"ideation failures: {fails}  pending next candidate: "
          f"{meta_get(con, 'pending_next_candidate') or '—'}")
    comp = con.execute(
        "SELECT decision, summary, cycle_n FROM completion WHERE project_id=? "
        "ORDER BY id DESC LIMIT 1", (project["id"],)).fetchone()
    if comp:
        print(f"last completion review: {comp['decision']} (cycle {comp['cycle_n']})"
              + (f" — {comp['summary']}" if comp["summary"] else ""))
    print(f"next due: {meta_get(con, 'next_due_at', '0')}  last success: {meta_get(con, 'last_success_at')}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config()
    con = connect()
    con.executescript(SCHEMA)
    alerts = []
    last_tick = meta_get(con, "last_tick_at")
    if last_tick:
        age = time.time() - datetime.fromisoformat(last_tick).timestamp()
        if age > 900:
            alerts.append(f"no tick for {int(age)}s (timer dead?)")
    last_ok = meta_get(con, "last_success_at")
    project = active_project(con)
    busy = bool(project and open_cycle(con, project["id"]))
    if busy and last_ok:
        age = time.time() - datetime.fromisoformat(last_ok).timestamp()
        if age > 2 * cfg["limits"]["stage_timeout_seconds"]:
            alerts.append(f"open cycle with no successful stage for {int(age)}s")
    if busy:
        blocked = con.execute("SELECT COUNT(*) FROM cycle WHERE project_id=? AND status='blocked'",
                              (project["id"],)).fetchone()[0]
        if blocked:
            alerts.append(f"{blocked} blocked cycle(s) need a human: factory retry|abort-cycle")
        spent = project_spent(con, project["id"])
        if spent > cfg["limits"]["project_budget_usd"]:
            alerts.append(f"project spent ${spent:.2f} > budget ${cfg['limits']['project_budget_usd']}")
    free = shutil.disk_usage(ROOT).free / 1e9
    if free < 3:
        alerts.append(f"disk free {free:.1f} GB < 3 GB")
    if not alerts:
        print("healthy")
        return 0
    ALERTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(ALERTS_PATH, "a") as f:
        for a in alerts:
            f.write(f"{utcnow()} {a}\n")
    for a in alerts:
        print(f"ALERT: {a}")
    return 1


def cmd_pause(args: argparse.Namespace) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PAUSE_PATH.touch()
    print("paused")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    PAUSE_PATH.unlink(missing_ok=True)
    print("resumed")
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    con = connect()
    project = active_project(con)
    cycle = open_cycle(con, project["id"]) if project else None
    if not cycle:
        print("no open cycle")
        return 0
    con.execute("UPDATE cycle SET status='open' WHERE id=?", (cycle["id"],))
    meta_set(con, "next_due_at", "0")
    con.commit()
    print(f"cycle {cycle['n']} re-armed")
    return 0


def cmd_abort_cycle(args: argparse.Namespace) -> int:
    con = connect()
    project = active_project(con)
    cycle = open_cycle(con, project["id"]) if project else None
    if not cycle:
        print("no open cycle")
        return 0
    con.execute("UPDATE cycle SET status='aborted', closed_at=? WHERE id=?",
                (utcnow(), cycle["id"]))
    con.commit()
    print(f"cycle {cycle['n']} aborted")
    return 0


def cmd_confirm_release(args: argparse.Namespace) -> int:
    con = connect()
    project = active_project(con)
    if not project or project["status"] != "release-proposed":
        print("error: no project awaiting release confirmation", file=sys.stderr)
        return 1
    con.execute("UPDATE project SET status='release-complete', completed_at=? WHERE id=?",
                (utcnow(), project["id"]))
    log_event(con, "release-confirmed", payload={"by": args.by})
    con.commit()
    print(f"project {project['slug']} release-complete (confirmed by {args.by})")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    con = connect()
    project = active_project(con)
    if not project:
        print("error: no active project", file=sys.stderr)
        return 1
    con.execute("UPDATE project SET status='archived', archive_reason=?, completed_at=? "
                "WHERE id=?", (args.reason, utcnow(), project["id"]))
    log_event(con, "project-archived", payload={"reason": args.reason})
    con.commit()
    cfg = load_config()
    cycles, detail = stop_reason_detail(con, cfg, project, args.reason)
    notify(con, cfg, f"Factory stopped: {project['slug']} ({args.reason})",
           f"{project['slug']} archived by human after {cycles} cycles: {args.reason} ({detail}).",
           {"project": project["slug"], "reason": args.reason, "cycles": int(cycles)})
    con.commit()
    print(f"project {project['slug']} archived ({args.reason}); the portfolio may open the next project")
    return 0


def cmd_notify_test(args: argparse.Namespace) -> int:
    con = connect()
    ensure_candidate_schema(con)
    cfg = load_config()
    notify(con, cfg, args.title, args.message, {"test": True})
    con.commit()
    return 0


def cmd_candidates(args: argparse.Namespace) -> int:
    con = connect()
    ensure_candidate_schema(con)
    rows = con.execute(
        "SELECT slug, name, status, total, adoption, verdict, approved_by, evidence_path "
        "FROM candidate ORDER BY CASE WHEN total IS NULL THEN 1 ELSE 0 END, total DESC, slug"
    ).fetchall()
    if not rows:
        print("no candidates; run 'factory scan --report <path>' or 'factory scan --json <path>'")
        return 0
    print(f"{'slug':<24} {'total':>5} {'adopt':>5}  {'status':<15} name")
    for r in rows:
        total = "" if r["total"] is None else f"{r['total']:g}"
        adoption = "" if r["adoption"] is None else f"{r['adoption']:g}"
        print(f"{r['slug']:<24} {total:>5} {adoption:>5}  {r['status']:<15} {r['name']}")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import run_stdio
    return run_stdio()


def build_parser() -> argparse.ArgumentParser:
    from . import __version__
    p = argparse.ArgumentParser(prog="factory", description=__doc__)
    p.add_argument("--version", action="version", version=f"factory {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").set_defaults(fn=cmd_init)
    sc = sub.add_parser("scan")
    sg = sc.add_mutually_exclusive_group(required=True)
    sg.add_argument("--report")
    sg.add_argument("--json")
    sc.set_defaults(fn=cmd_scan)
    sub.add_parser("rank").set_defaults(fn=cmd_rank)
    ev = sub.add_parser("evidence")
    ev.add_argument("slug")
    ev.set_defaults(fn=cmd_evidence)
    ap = sub.add_parser("approve")
    ap.add_argument("slug")
    ap.add_argument("--by", required=True)
    ap.add_argument("--github", choices=["private", "public"])
    ap.set_defaults(fn=cmd_approve)
    np = sub.add_parser("new-project")
    np.add_argument("--slug")
    np.add_argument("--repo")
    np.add_argument("--thesis", default="")
    np.add_argument("--candidate")
    np.add_argument("--github", choices=["private", "public"])
    np.set_defaults(fn=cmd_new_project)
    nc = sub.add_parser("new-cycle")
    nc.add_argument("--feature", required=True)
    nc.set_defaults(fn=cmd_new_cycle)
    sub.add_parser("candidates").set_defaults(fn=cmd_candidates)
    nt = sub.add_parser("notify-test")
    nt.add_argument("--title", default="Factory notification test")
    nt.add_argument("--message", default="Notifications are configured.")
    nt.set_defaults(fn=cmd_notify_test)
    sub.add_parser("mcp").set_defaults(fn=cmd_mcp)
    sub.add_parser("tick").set_defaults(fn=cmd_tick)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    sub.add_parser("pause").set_defaults(fn=cmd_pause)
    sub.add_parser("resume").set_defaults(fn=cmd_resume)
    sub.add_parser("retry").set_defaults(fn=cmd_retry)
    sub.add_parser("abort-cycle").set_defaults(fn=cmd_abort_cycle)
    cr = sub.add_parser("confirm-release")
    cr.add_argument("--by", required=True)
    cr.set_defaults(fn=cmd_confirm_release)
    ar = sub.add_parser("archive")
    ar.add_argument("--reason", required=True,
                    choices=["market-miss", "maintain-expired", "kill", "pivot",
                             "cycle-limit", "budget-exhausted", "blocked",
                             "ideation-exhausted", "agent-done",
                             "hard-cycle-limit"])
    ar.set_defaults(fn=cmd_archive)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
