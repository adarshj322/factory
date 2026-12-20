import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from factory import cli as factory

REPORT = """# Fixture report

## 4. The Scoring Rubric and Candidate Screen

| Rank | Idea | C1 | C2 | C3 | C4 | C8 | Star /65 | C5 | C6 | C7 | Adoption /35 | Total | Verdict |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | Alpha — wedge tool | 13 | 14 | 13 | 10 | 5 | 55 | 14 | 9 | 7 | 30 | **85** | BUILD #1 |
| 2 | Beta — watch tool | 9 | 10 | 8 | 8 | 5 | 40 | 10 | 8 | 6 | 24 | **64** | watch |
| 3 | Gamma — clone | 10 | 10 | 5 | 9 | 5 | 39 | 10 | 8 | 6 | 24 | raw 63 → **49 capped** | no-go (G2 fail) |

## 5. The Top 10 Project Ideas

### A. Alpha — wedge tool (85/100)

**Pitch.** A demo.

### B. Beta — watch tool (64/100)

**Pitch.** A watch item.
"""


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        factory.ROOT = root
        factory.STATE_DIR = root / "state"
        factory.DB_PATH = factory.STATE_DIR / "journal.db"
        factory.LOCK_PATH = factory.STATE_DIR / "factory.lock"
        factory.PAUSE_PATH = factory.STATE_DIR / "PAUSED"
        factory.ALERTS_PATH = factory.STATE_DIR / "alerts.log"
        factory.RUNS_DIR = root / "runs"
        factory.EVIDENCE_DIR = root / "evidence"
        factory.PROJECTS_DIR = root / "projects"
        factory.CONFIG_PATH = root / "factory.toml"
        factory.PROMPTS_DIR = root / "prompts"
        factory.BACKLOG_PATH = root / "backlog.md"
        factory.CONFIG_PATH.write_text(
            "[selection]\nmin_total = 70\nmin_adoption = 24\nhype_cap = 49\n")
        self.root = root
        self.report = root / "report.md"
        self.report.write_text(REPORT)
        self.cli("init")

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = factory.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        con = factory.connect()
        con.row_factory = sqlite3.Row
        try:
            return {r["slug"]: r for r in con.execute("SELECT * FROM candidate")}
        finally:
            con.close()

    def test_scan_rank_evidence_approve_new_project(self):
        code, out, err = self.cli("scan", "--report", str(self.report))
        self.assertEqual(code, 0, err)
        self.assertIn("imported 3 candidate", out)
        rows = self.rows()
        self.assertEqual(set(rows), {"alpha", "beta", "gamma"})
        self.assertIn("Alpha — wedge tool", rows["alpha"]["profile"])

        code, out, err = self.cli("rank")
        self.assertEqual(code, 0, err)
        self.assertLess(out.index("alpha"), out.index("beta"))
        rows = self.rows()
        self.assertEqual(rows["alpha"]["status"], "ranked")
        self.assertEqual(rows["alpha"]["total"], 85)
        self.assertEqual(rows["beta"]["status"], "parked")
        self.assertEqual(rows["gamma"]["status"], "parked")
        self.assertEqual(rows["gamma"]["total"], 49)
        detail = json.loads(rows["gamma"]["score_detail"])
        self.assertTrue(detail["capped"])
        self.assertIn("G2_wedge", detail["gate_failures"])

        code, out, err = self.cli("evidence", "alpha")
        self.assertEqual(code, 0, err)
        packet = factory.EVIDENCE_DIR / "alpha.md"
        self.assertTrue(packet.exists())
        self.assertIn("Human go / no-go", packet.read_text())
        self.assertEqual(self.rows()["alpha"]["status"], "packet-ready")

        code, out, err = self.cli("approve", "alpha", "--by", "Ada Lovelace")
        self.assertEqual(code, 0, err)
        row = self.rows()["alpha"]
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["approved_by"], "Ada Lovelace")

        code, out, err = self.cli("new-project", "--candidate", "alpha")
        self.assertEqual(code, 0, err)
        repo = factory.PROJECTS_DIR / "alpha"
        self.assertTrue((repo / ".git").exists())
        self.assertIn("Alpha", (repo / "README.md").read_text())
        con = factory.connect()
        project = con.execute("SELECT * FROM project WHERE slug='alpha'").fetchone()
        con.close()
        self.assertIsNotNone(project)
        self.assertEqual(self.rows()["alpha"]["status"], "project-created")

    def test_new_project_refuses_unapproved_candidate(self):
        self.cli("scan", "--report", str(self.report))
        self.cli("rank")
        code, out, err = self.cli("new-project", "--candidate", "beta")
        self.assertEqual(code, 1)
        self.assertIn("not approved", err)
        con = factory.connect()
        self.assertIsNone(con.execute("SELECT 1 FROM project").fetchone())
        con.close()

    def test_approve_requires_packet_and_human_name(self):
        self.cli("scan", "--report", str(self.report))
        self.cli("rank")
        code, _, err = self.cli("approve", "alpha", "--by", "Ada")
        self.assertEqual(code, 1)
        self.assertIn("packet-ready", err)
        self.cli("evidence", "alpha")
        code, _, err = self.cli("approve", "alpha", "--by", "   ")
        self.assertEqual(code, 1)
        self.assertIn("human name", err)

    def test_json_feed_rank_computes_rubric(self):
        feed = self.root / "feed.json"
        feed.write_text(json.dumps({"candidates": [{
            "slug": "solo", "name": "Solo", "pitch": "p",
            "scores": {"demo": 15, "distribution": 15, "category_wedge": 15,
                       "repeat_loop": 15, "factory_speed": 5, "star_to_use": 15,
                       "verification": 10, "contributors": 10},
            "gates": {"G1_factory_feasible": True, "G2_wedge": True,
                      "G3_independent_demand": True, "G4_organic": True},
        }]}))
        code, out, err = self.cli("scan", "--json", str(feed))
        self.assertEqual(code, 0, err)
        self.cli("rank")
        row = self.rows()["solo"]
        self.assertEqual(row["total"], 100)
        self.assertEqual(row["adoption"], 35)
        self.assertEqual(row["status"], "ranked")


if __name__ == "__main__":
    unittest.main()
