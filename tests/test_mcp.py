import io
import json
import tempfile
import unittest
from pathlib import Path

from factory import cli, mcp_server

REPORT = """# Fixture report

## 4. The Scoring Rubric and Candidate Screen

| Rank | Idea | C1 | C2 | C3 | C4 | C8 | Star /65 | C5 | C6 | C7 | Adoption /35 | Total | Verdict |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | Alpha — wedge tool | 13 | 14 | 13 | 10 | 5 | 55 | 14 | 9 | 7 | 30 | **85** | BUILD #1 |
| 2 | Beta — watch tool | 9 | 10 | 8 | 8 | 5 | 40 | 10 | 8 | 6 | 24 | **64** | watch |

## 5. The Top 10 Project Ideas

### A. Alpha — wedge tool (85/100)

**Pitch.** A demo.
"""


def call_tool(name: str, arguments: dict) -> dict:
    resp = mcp_server.handle_message({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    text = resp["result"]["content"][0]["text"]
    return json.loads(text)


class McpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cli.ROOT = root
        cli.STATE_DIR = root / "state"
        cli.DB_PATH = cli.STATE_DIR / "journal.db"
        cli.LOCK_PATH = cli.STATE_DIR / "factory.lock"
        cli.PAUSE_PATH = cli.STATE_DIR / "PAUSED"
        cli.ALERTS_PATH = cli.STATE_DIR / "alerts.log"
        cli.RUNS_DIR = root / "runs"
        cli.PROMPTS_DIR = root / "prompts"
        cli.BACKLOG_PATH = root / "backlog.md"
        cli.EVIDENCE_DIR = root / "evidence"
        cli.PROJECTS_DIR = root / "projects"
        cli.CONFIG_PATH = root / "factory.toml"
        cli.CONFIG_PATH.write_text(
            "[selection]\nmin_total = 70\nmin_adoption = 24\nhype_cap = 49\n")
        self.root = root
        self.report = root / "report.md"
        self.report.write_text(REPORT)
        cli.main(["init"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_initialize_list_and_no_human_gate_tools(self):
        init = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        })
        self.assertEqual(init["result"]["serverInfo"]["name"], "factory")
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertIsNone(mcp_server.handle_message({
            "jsonrpc": "2.0", "method": "notifications/initialized"}))
        listed = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertEqual(names, ["factory_status", "factory_candidates",
                                 "factory_scan", "factory_rank",
                                 "factory_evidence", "factory_tick"])
        for forbidden in ("approve", "archive", "new_project", "confirm_release",
                          "retry", "abort"):
            self.assertFalse(any(forbidden in n for n in names))
        unknown = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 3, "method": "nope"})
        self.assertEqual(unknown["error"]["code"], -32601)

    def test_scan_rank_candidates_evidence_and_status(self):
        scan = call_tool("factory_scan", {"report": str(self.report)})
        self.assertEqual(scan["exit_code"], 0)
        self.assertIn("imported 2 candidate", scan["stdout"])
        ranked = call_tool("factory_rank", {})
        self.assertEqual(ranked["exit_code"], 0)
        self.assertIn("alpha", ranked["stdout"])
        cands = call_tool("factory_candidates", {})["candidates"]
        by_slug = {c["slug"]: c for c in cands}
        self.assertEqual(by_slug["alpha"]["status"], "ranked")
        self.assertEqual(by_slug["alpha"]["total"], 85)
        self.assertEqual(by_slug["beta"]["status"], "parked")
        ev = call_tool("factory_evidence", {"slug": "alpha"})
        self.assertEqual(ev["exit_code"], 0)
        self.assertTrue((cli.EVIDENCE_DIR / "alpha.md").exists())
        status = call_tool("factory_status", {})
        self.assertEqual(status["exit_code"], 0)
        self.assertIn("no active project", status["stdout"])
        bad = call_tool("factory_scan", {})
        self.assertTrue(bad["error"])
        missing = call_tool("factory_evidence", {})
        self.assertEqual(missing["error"], "slug is required")

    def test_tick_is_refused_when_paused_and_stdio_roundtrip(self):
        cli.cmd_pause(None)
        tick = call_tool("factory_tick", {})
        self.assertFalse(tick["started"])
        self.assertIn("paused", tick["reason"])
        inp = io.StringIO("\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        ]) + "\n")
        out = io.StringIO()
        self.assertEqual(mcp_server.run_stdio(inp, out), 0)
        lines = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1]["result"], {})


if __name__ == "__main__":
    unittest.main()
