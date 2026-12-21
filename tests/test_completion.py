import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from factory import cli

CONFIG = """[limits]
stage_timeout_seconds = 60
test_timeout_seconds = 60
max_cycles = 3
project_budget_usd = 0
tick_min_interval_seconds = 60

[project]
repo = "."
test_command = ["python3", "-m", "unittest", "quiet"]
protected = []

[selection]
min_total = 70
min_adoption = 24
hype_cap = 49

[lifecycle]
auto_ideate = true
auto_stop = true
auto_start_approved = true
ideation_cooldown_seconds = 10
ideation_timeout_seconds = 5
max_ideation_failures = 2
completion_gate = true
completion_review_every_cycles = 1
completion_timeout_seconds = 5
hard_max_cycles = 25
"""

SCORES = {"demo": 15, "distribution": 15, "category_wedge": 15,
          "repeat_loop": 15, "factory_speed": 5, "star_to_use": 15,
          "verification": 10, "contributors": 10}
GATES = {"G1_factory_feasible": True, "G2_wedge": True,
         "G3_independent_demand": True, "G4_organic": True}


class CompletionTests(unittest.TestCase):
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
        cli.CONFIG_PATH.write_text(CONFIG)
        self.root = root
        self.run_cli("init")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def insert_project(self, slug="alpha"):
        repo = self.root / "repo"
        repo.mkdir(exist_ok=True)
        con = cli.connect()
        con.executescript(cli.SCHEMA)
        con.execute("INSERT INTO project(slug, repo, thesis, status, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (slug, str(repo), "A test thesis", "active", cli.utcnow()))
        con.execute("UPDATE candidate SET status='project-created' WHERE slug=?", (slug,))
        con.commit()
        con.close()

    def scan_feed(self, rows):
        feed = self.root / "feed.json"
        feed.write_text(json.dumps({"candidates": [
            {"slug": slug, "name": slug.title(), "pitch": "pitch",
             "scores": SCORES, "gates": GATES, "hype_cap": False}
            for slug in rows]}))
        self.assertEqual(self.run_cli("scan", "--json", str(feed))[0], 0)
        self.assertEqual(self.run_cli("rank")[0], 0)

    def test_completion_review_done_and_continue(self):
        self.insert_project()
        con = cli.connect()
        project = cli.active_project(con)
        original = cli.run_executor
        cli.run_executor = lambda cfg, prompt, title, cwd, timeout: (
            (cli.STATE_DIR / "completion.json").write_text(json.dumps({
                "decision": "done", "summary": "Core product ready",
                "remaining_gaps": []})),
            {"exit_code": 0, "timed_out": False, "session": "s1", "cost": 0.02,
             "text": "reviewed", "stderr": "", "duration": 1})[1]
        try:
            self.assertEqual(cli.completion_review(con, cli.load_config(), project, 3), "done")
        finally:
            cli.run_executor = original
        row = con.execute("SELECT decision, summary, gaps FROM completion").fetchone()
        self.assertEqual(row["decision"], "done")
        self.assertEqual(row["summary"], "Core product ready")
        self.assertEqual(cli.meta_get(con, "completion_pending"), "")
        self.assertTrue((cli.RUNS_DIR / "completion-p1-a1" / "receipt.md").exists())

        cli.run_executor = lambda cfg, prompt, title, cwd, timeout: (
            (cli.STATE_DIR / "completion.json").write_text(json.dumps({
                "decision": "continue", "summary": "Missing docs",
                "remaining_gaps": ["Add install docs"]})),
            {"exit_code": 0, "timed_out": False, "session": "s2", "cost": 0.01,
             "text": "reviewed", "stderr": "", "duration": 1})[1]
        try:
            self.assertEqual(cli.completion_review(con, cli.load_config(), project, 4), "continue")
        finally:
            cli.run_executor = original
        rows = con.execute("SELECT decision, gaps FROM completion ORDER BY id").fetchall()
        con.close()
        self.assertEqual([r["decision"] for r in rows], ["done", "continue"])
        self.assertEqual(json.loads(rows[1]["gaps"]), ["Add install docs"])

    def test_publish_sets_completion_pending_without_stopping(self):
        self.insert_project()
        con = cli.connect()
        con.executescript(cli.SCHEMA)
        cfg = cli.load_config()
        project = cli.active_project(con)
        cycle = cli.create_cycle(con, cfg, project, "feature one")
        cli.execute_stage(con, cfg, project, cycle, "publish")
        con.close()
        con = cli.connect()
        meta = {r["key"]: r["value"] for r in con.execute("SELECT key,value FROM meta")}
        proj = con.execute("SELECT status FROM project WHERE id=1").fetchone()
        cyc = con.execute("SELECT status FROM cycle WHERE id=1").fetchone()
        con.close()
        self.assertEqual(meta.get("completion_pending"), "1")
        self.assertEqual(proj["status"], "active")
        self.assertEqual(cyc["status"], "done")

    def test_tick_completion_done_archives_and_queues_next_candidate(self):
        self.scan_feed(["alpha", "delta"])
        self.insert_project("alpha")
        con = cli.connect()
        con.execute("INSERT INTO cycle(project_id, n, feature, status, opened_at) "
                    "VALUES(1,1,'done feature','done',?)", (cli.utcnow(),))
        cli.meta_set(con, "completion_pending", "1")
        con.commit()
        con.close()
        original = cli.run_executor
        cli.run_executor = lambda cfg, prompt, title, cwd, timeout: (
            (cli.STATE_DIR / "completion.json").write_text(json.dumps({
                "decision": "done", "summary": "Ready to ship",
                "remaining_gaps": []})),
            {"exit_code": 0, "timed_out": False, "session": "s1", "cost": 0.01,
             "text": "reviewed", "stderr": "", "duration": 1})[1]
        try:
            code, out, err = self.run_cli("tick")
        finally:
            cli.run_executor = original
        self.assertEqual(code, 0, err)
        self.assertIn("auto-stopped (agent-done)", out)
        con = cli.connect()
        proj = con.execute("SELECT status, archive_reason FROM project WHERE slug='alpha'").fetchone()
        cand = con.execute("SELECT status, evidence_path FROM candidate WHERE slug='delta'").fetchone()
        con.close()
        self.assertEqual(proj["status"], "archived")
        self.assertEqual(proj["archive_reason"], "agent-done")
        self.assertEqual(cand["status"], "packet-ready")
        self.assertTrue(Path(cand["evidence_path"]).exists())
        notif = (cli.STATE_DIR / "notifications.jsonl").read_text()
        self.assertIn("agent-done", notif)
        self.assertIn("delta", notif)
        self.assertIn("Factory stopped", notif)

    def test_tick_completion_continue_resumes_loop(self):
        self.insert_project("alpha")
        con = cli.connect()
        con.execute("INSERT INTO cycle(project_id, n, feature, status, opened_at) "
                    "VALUES(1,1,'done feature','done',?)", (cli.utcnow(),))
        cli.meta_set(con, "completion_pending", "1")
        con.commit()
        con.close()
        original = cli.run_executor
        cli.run_executor = lambda cfg, prompt, title, cwd, timeout: (
            (cli.STATE_DIR / "completion.json").write_text(json.dumps({
                "decision": "continue", "summary": "Need more work",
                "remaining_gaps": ["Add signing"]})),
            {"exit_code": 0, "timed_out": False, "session": "s1", "cost": 0.01,
             "text": "reviewed", "stderr": "", "duration": 1})[1]
        try:
            code, out, err = self.run_cli("tick")
        finally:
            cli.run_executor = original
        self.assertEqual(code, 0, err)
        self.assertIn("completion review: continue", out)
        con = cli.connect()
        proj = con.execute("SELECT status FROM project WHERE slug='alpha'").fetchone()
        pending = cli.meta_get(con, "completion_pending")
        cycles = con.execute("SELECT COUNT(*) FROM cycle").fetchone()[0]
        con.close()
        self.assertEqual(proj["status"], "active")
        self.assertEqual(pending, "")
        self.assertEqual(cycles, 1)

    def test_notify_command_hook_and_log(self):
        con = cli.connect()
        cfg = cli.load_config()
        outfile = self.root / "hook.txt"
        cfg["notifications"] = {"command": [
            "/usr/bin/python3", "-c",
            "import sys,pathlib; pathlib.Path(sys.argv[1]).write_text(sys.argv[2])",
            str(outfile), "{title}|{message}"]}
        res = cli.notify(con, cfg, "Title T", "Message M", {"reason": "test"})
        con.commit()
        con.close()
        self.assertEqual(res["command"]["exit"], 0)
        self.assertEqual(outfile.read_text(), "Title T|Message M")
        lines = (cli.STATE_DIR / "notifications.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["payload"]["reason"], "test")
        self.assertIn("Title T: Message M", (cli.STATE_DIR / "notifications.log").read_text())

    def test_hard_cycle_limit_safety_ceiling(self):
        self.insert_project("alpha")
        con = cli.connect()
        for n in range(1, 26):
            con.execute("INSERT INTO cycle(project_id, n, feature, status, opened_at) "
                        "VALUES(1,?,?,'done',?)", (n, f"f{n}", cli.utcnow()))
        con.commit()
        project = cli.active_project(con)
        self.assertEqual(cli.project_stop_reason(con, cli.load_config(), project),
                         "hard-cycle-limit")
        con.close()


if __name__ == "__main__":
    unittest.main()
