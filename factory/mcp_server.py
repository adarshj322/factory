"""Stdio MCP server exposing safe factory orchestration tools.

Human-only gates (approve, archive, confirm-release, new-project, retry/abort)
are intentionally not exposed as MCP tools; keep them on the CLI.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__
from . import cli

TOOLS = [
    {
        "name": "factory_status",
        "description": "Show paused state, active project, open cycle/runs and spend.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "factory_candidates",
        "description": "List scanned/ranked/approved candidates from the selection journal.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "factory_scan",
        "description": "Import candidate opportunities from a scored report Markdown table or a JSON feed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "report": {"type": "string", "description": "Path to research report Markdown"},
                "json_path": {"type": "string", "description": "Path to candidate feed JSON"},
            },
        },
    },
    {
        "name": "factory_rank",
        "description": "Score candidates with the 65/35 rubric, gates, floors and hype cap.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "factory_evidence",
        "description": "Write the evidence packet for a ranked candidate.",
        "inputSchema": {
            "type": "object",
            "properties": {"slug": {"type": "string"}},
            "required": ["slug"],
        },
    },
    {
        "name": "factory_tick",
        "description": "Start one factory tick detached in the background and return its pid/log.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _text_result(obj: object, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(obj, indent=2, sort_keys=True)}],
        "isError": is_error,
    }


def _call_cli(func, args: argparse.Namespace) -> dict:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = func(args)
    return {"exit_code": int(code), "stdout": out.getvalue(), "stderr": err.getvalue()}


def _tick_env() -> dict:
    env = os.environ.copy()
    env["FACTORY_HOME"] = str(cli.ROOT)
    if cli.CONFIG_PATH != cli.ROOT / "factory.toml":
        env["FACTORY_CONFIG"] = str(cli.CONFIG_PATH)
    if cli.STATE_DIR != cli.ROOT / "state":
        env["FACTORY_STATE_DIR"] = str(cli.STATE_DIR)
    if cli.BACKLOG_PATH != cli.ROOT / "backlog.md":
        env["FACTORY_BACKLOG"] = str(cli.BACKLOG_PATH)
    if cli.PROMPTS_DIR != cli.ROOT / "prompts":
        env["FACTORY_PROMPTS_DIR"] = str(cli.PROMPTS_DIR)
    existing = env.get("PYTHONPATH", "")
    pkg_root = str(cli.PACKAGE_ROOT)
    env["PYTHONPATH"] = pkg_root + (os.pathsep + existing if existing else "")
    return env


def call_tool(name: str, arguments: dict) -> dict:
    try:
        if name == "factory_status":
            return _text_result(_call_cli(cli.cmd_status, argparse.Namespace()))
        if name == "factory_candidates":
            con = cli.connect()
            try:
                cli.ensure_candidate_schema(con)
                rows = con.execute(
                    "SELECT slug, name, status, total, adoption, verdict, approved_by, "
                    "approved_at, evidence_path, report_path FROM candidate "
                    "ORDER BY CASE WHEN total IS NULL THEN 1 ELSE 0 END, total DESC, slug"
                ).fetchall()
            finally:
                con.close()
            return _text_result({"candidates": [dict(r) for r in rows]})
        if name == "factory_scan":
            report = arguments.get("report")
            json_path = arguments.get("json_path")
            if bool(report) == bool(json_path):
                return _text_result({"error": "provide exactly one of report or json_path"}, True)
            return _text_result(_call_cli(
                cli.cmd_scan, argparse.Namespace(report=report, json=json_path)))
        if name == "factory_rank":
            return _text_result(_call_cli(cli.cmd_rank, argparse.Namespace()))
        if name == "factory_evidence":
            slug = arguments.get("slug")
            if not slug:
                return _text_result({"error": "slug is required"}, True)
            return _text_result(_call_cli(cli.cmd_evidence, argparse.Namespace(slug=str(slug))))
        if name == "factory_tick":
            if cli.PAUSE_PATH.exists():
                return _text_result({"started": False, "reason": "factory is paused; "
                                     "a human must run 'factory resume'"})
            cli.STATE_DIR.mkdir(parents=True, exist_ok=True)
            log_path = cli.STATE_DIR / "mcp-tick.log"
            with log_path.open("ab") as log:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "factory", "tick"],
                    cwd=str(cli.ROOT), env=_tick_env(), stdout=log,
                    stderr=subprocess.STDOUT, start_new_session=True)
            return _text_result({"started": True, "pid": proc.pid,
                                 "log": str(log_path), "workspace": str(cli.ROOT)})
        return _text_result({"error": f"unknown tool: {name}"}, True)
    except Exception as e:  # keep tool errors inside MCP responses
        return _text_result({"error": f"{type(e).__name__}: {e}"}, True)


def handle_message(message: object) -> dict | None:
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    mid = message.get("id")
    method = message.get("method")
    if method == "initialize":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        result = {
            "protocolVersion": params.get("protocolVersion") or "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "factory", "version": __version__},
        }
    elif method == "notifications/initialized":
        return None
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        result = call_tool(str(params.get("name", "")), params.get("arguments") or {})
    else:
        if mid is None:
            return None
        return {"jsonrpc": "2.0", "id": mid,
                "error": {"code": -32601, "message": f"Method not found: {method}"}}
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def run_stdio(inp=None, out=None) -> int:
    in_stream = inp or sys.stdin
    out_stream = out or sys.stdout
    for line in in_stream:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = handle_message(message)
        if response is not None:
            out_stream.write(json.dumps(response, separators=(",", ":")) + "\n")
            out_stream.flush()
    return 0
