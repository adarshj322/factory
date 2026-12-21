import contextlib
import io
import json
import tempfile
import time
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
completion_gate = false
"""

SCORES = {"demo": 15, "distribution": 15, "category_wedge": 15,
          "repeat_loop": 15, "factory_speed": 5, "star_to_use": 15,
          "verification": 10, "contributors": 10}
GATES = {"G1_factory_feasible": True, "G2_wedge": True,
         "G3_independent_demand": True, "G4_organic": True}


class LifecycleTests(unittest.TestCase):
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

    def insert_project(self, slug="demo"):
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

    def test_ideate_feature_success_and_tick_opens_cycle(self):
        self.insert_project()
        writes = []

        def fake_run(cfg, prompt, title, cwd, timeout):
            path = cli.STATE_DIR / "next-feature.txt"
            path.write_text("- [ ] Add widget export with tests\n")
            writes.append((title, timeout, path))
            return {"exit_code": 0, "timed_out": False, "session": "s1",
                    "cost": 0.01, "text": "proposed", "stderr": "", "duration": 1}

        original = cli.run_executor
        cli.run_executor = fake_run
        try:
            code, out, err = self.run_cli("tick")
        finally:
            cli.run_executor = original
        self.assertEqual(code, 0, err)
        self.assertIn("opened cycle 1: Add widget export with tests", out)
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][0], "factory demo ideate a1")
        self.assertIn("- [ ] Add widget export with tests", cli.BACKLOG_PATH.read_text())
        con = cli.connect()
        cycle = con.execute("SELECT feature, status FROM cycle").fetchone()
        disc = con.execute("SELECT status, idea, cost_usd FROM discovery").fetchone()
        con.close()
        self.assertEqual(cycle["feature"], "Add widget export with tests")
        self.assertEqual(cycle["status"], "open")
        self.assertEqual(disc["status"], "done")
        self.assertEqual(disc["cost_usd"], 0.01)

    def test_ideation_failure_counts_and_cooldown(self):
        self.insert_project()
        original = cli.run_executor
        cli.run_executor = lambda cfg, prompt, title, cwd, timeout: {
            "exit_code": 1, "timed_out": False, "session": "s1", "cost": 0.0,
            "text": "", "stderr": "boom", "duration": 1}
        try:
            code, out, err = self.run_cli("tick")
        finally:
            cli.run_executor = original
        self.assertEqual(code, 0)
        self.assertIn("no open cycle; ideation produced no feature", out)
        con = cli.connect()
        meta = {r["key"]: r["value"] for r in con.execute("SELECT key,value FROM meta")}
        disc = con.execute("SELECT status, error FROM discovery").fetchone()
        con.close()
        self.assertEqual(meta["ideation_failures_1"], "1")
        self.assertGreater(float(meta["next_due_at"]), time.time())
        self.assertEqual(disc["status"], "failed")
        self.assertIn("boom", disc["error"])

    def test_stop_on_cycle_limit_queues_next_candidate_and_tick_starts_after_human_go(self):
        self.scan_feed(["alpha", "delta"])
        self.insert_project("alpha")
        con = cli.connect()
        for n in (1, 2, 3):
            con.execute("INSERT INTO cycle(project_id, n, feature, status, opened_at) "
                        "VALUES(1,?,?,'done',?)", (n, f"feature {n}", cli.utcnow()))
        con.commit()
        project = cli.active_project(con)
        con.close()
        self.assertEqual(cli.project_stop_reason(cli.connect(), cli.load_config(), project),
                         "cycle-limit")

        # Stop automatically and prepare the next candidate for a human decision.
        code, out, err = self.run_cli("tick")
        self.assertEqual(code, 0, err)
        self.assertIn("auto-stopped (cycle-limit)", out)
        con = cli.connect()
        proj = con.execute("SELECT status, archive_reason FROM project WHERE slug='alpha'").fetchone()
        cands = {r["slug"]: r for r in con.execute("SELECT slug,status,evidence_path FROM candidate")}
        con.close()
        self.assertEqual(proj["status"], "archived")
        self.assertEqual(proj["archive_reason"], "cycle-limit")
        self.assertEqual(cands["alpha"]["status"], "project-created")
        self.assertIn(cands["delta"]["status"], ("packet-ready", "approved"))
        self.assertEqual(cands["delta"]["status"], "packet-ready")
        self.assertTrue(Path(cands["delta"]["evidence_path"]).exists())
        self.assertIn("cycle-limit", (cli.STATE_DIR / "notifications.jsonl").read_text())

        # Human go, then the next tick starts the approved project automatically.
        code, out, err = self.run_cli("approve", "delta", "--by", "Ada Lovelace")
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli("tick")
        self.assertEqual(code, 0, err)
        self.assertIn("started approved project delta", out)
        con = cli.connect()
        new_project = con.execute("SELECT status, repo FROM project WHERE slug='delta'").fetchone()
        new_cand = con.execute("SELECT status FROM candidate WHERE slug='delta'").fetchone()
        con.close()
        self.assertEqual(new_project["status"], "active")
        self.assertTrue((Path(new_project["repo"]) / ".git").exists())
        self.assertEqual(new_cand["status"], "project-created")

    def test_ideation_exhaustion_triggers_stop(self):
        self.scan_feed(["alpha", "delta"])
        self.insert_project("alpha")
        con = cli.connect()
        cli.meta_set(con, "ideation_failures_1", "2")
        con.commit()
        project = cli.active_project(con)
        con.close()
        self.assertEqual(cli.project_stop_reason(cli.connect(), cli.load_config(), project),
                         "ideation-exhausted")
        code, out, err = self.run_cli("tick")
        self.assertEqual(code, 0, err)
        self.assertIn("auto-stopped (ideation-exhausted)", out)


if __name__ == "__main__":
    unittest.main()
