"""Unit tests for all 4 deterministic PLE verification pillars & harness injection."""

from __future__ import annotations

import asyncio
import json
import pathlib
import sys
import tempfile
import unittest
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "verifiers"))

import harness  # noqa: E402
import verify_audit  # noqa: E402
import verify_ledger  # noqa: E402
import verify_mep_graph  # noqa: E402
import verify_physics  # noqa: E402


class TestVerifiers(unittest.TestCase):

  def test_pillar1_ledger_predicates(self):
    with tempfile.TemporaryDirectory() as td:
      d = pathlib.Path(td)
      (d / "bom.csv").write_text(
          "tag,voltage_v,status\nCB-1,480,OK\nCB-2,480,OK\nCB-3,208,OK\n",
          encoding="utf-8",
      )
      ledger = {
          "deliverables": ["bom.csv"],
          "predicates": [
              {
                  "name": "all_status_ok",
                  "source": "bom.csv",
                  "field": "status",
                  "op": "eq",
                  "value": "OK",
                  "quantifier": "all",
              },
              {
                  "name": "at_least_two_480v",
                  "source": "bom.csv",
                  "field": "voltage_v",
                  "op": "ge",
                  "value": 480,
                  "quantifier": "count_ge",
                  "count": 2,
              },
          ],
      }
      lp = d / "spec_ledger.json"
      lp.write_text(json.dumps(ledger), encoding="utf-8")
      rep = verify_ledger.verify_ledger(lp, d)
      self.assertTrue(rep["ok"])
      self.assertEqual(rep["predicates_passed"], 2)

      # Failing predicate
      ledger["predicates"].append({
          "name": "all_480v_should_fail",
          "source": "bom.csv",
          "field": "voltage_v",
          "op": "eq",
          "value": 480,
          "quantifier": "all",
      })
      lp.write_text(json.dumps(ledger), encoding="utf-8")
      rep2 = verify_ledger.verify_ledger(lp, d)
      self.assertFalse(rep2["ok"])
      self.assertEqual(rep2["results"][-1]["failed_indices"], [2])

  def test_pillar2_physics_units_crosscheck_invariance(self):
    self.assertAlmostEqual(verify_physics.convert_unit(10.0, "kip", "kN"), 44.482216, places=4)
    self.assertAlmostEqual(verify_physics.convert_unit(212.0, "F", "C"), 100.0, places=6)
    with self.assertRaises(ValueError):
      verify_physics.convert_unit(1.0, "kip", "m")

    self.assertTrue(verify_physics.cross_check(125.000, 125.005, rtol=1e-4)["ok"])
    self.assertFalse(verify_physics.cross_check(125.000, 126.000, rtol=1e-4)["ok"])

    inv = verify_physics.check_invariance({
        "tol": 1e-4,
        "balances": [{"name": "chilled_water", "inflows": [500, 300], "outflows": [800]}],
        "equilibrium": [{"name": "beam", "vectors": [[0, 100, 0], [0, -40, 0], [0, -60, 0]]}],
    })
    self.assertTrue(inv["ok"])

  def test_pillar3_mep_graph_clearance_and_topology(self):
    clean = {
        "min_clearance": 0.15,
        "segments": [
            {"id": "cw1", "system": "CW", "p0": [0, 0, 3], "p1": [10, 0, 3], "radius": 0.1},
            {"id": "cw2", "system": "CW", "p0": [10, 0, 3], "p1": [10, 5, 3], "radius": 0.1},
            {"id": "el1", "system": "ELEC", "p0": [0, 2, 3.6], "p1": [10, 2, 3.6], "radius": 0.1},
        ],
        "obstacles": [
            {"id": "col1", "min": [4, 4, 0], "max": [5, 5, 4]},
        ],
        "networks": [
            {"system": "CW", "source": [0, 0, 3], "sinks": [[10, 5, 3]]},
        ],
    }
    rep = verify_mep_graph.verify_routing(clean)
    self.assertTrue(rep["ok"], rep)

    # Introduce clash + disconnected sink
    bad = json.loads(json.dumps(clean))
    bad["segments"][2]["p0"] = [0, 0.1, 3.0]
    bad["segments"][2]["p1"] = [10, 0.1, 3.0]
    bad["networks"][0]["sinks"].append([20, 20, 3])
    rep_bad = verify_mep_graph.verify_routing(bad)
    self.assertFalse(rep_bad["ok"])
    self.assertTrue(len(rep_bad["clashes"]) >= 1)
    self.assertEqual(len(rep_bad["unreachable_sinks"]), 1)

  def test_pillar4_audit_deliverables_and_margins(self):
    with tempfile.TemporaryDirectory() as td:
      d = pathlib.Path(td)
      (d / "report.md").write_text("# Verified Engineering Report\n", encoding="utf-8")
      (d / "data.json").write_text('{"fos": 1.55}', encoding="utf-8")
      ledger = {
          "deliverables": ["report.md", "data.json"],
          "constraints": [
              {"name": "fos", "actual": 1.55, "limit": 1.50, "sense": ">="},
              {"name": "voltage_drop_pct", "actual": 2.97, "limit": 3.00, "sense": "<="},
          ],
      }
      lp = d / "spec_ledger.json"
      lp.write_text(json.dumps(ledger), encoding="utf-8")
      rep = verify_audit.run_audit(lp, d)
      self.assertTrue(rep["ok"])
      self.assertTrue(rep["constraints"][1]["binding_warning"])

      # Missing deliverable fails audit
      ledger["deliverables"].append("missing.pdf")
      lp.write_text(json.dumps(ledger), encoding="utf-8")
      rep_miss = verify_audit.run_audit(lp, d)
      self.assertFalse(rep_miss["ok"])

  def test_pillar4_zip_deep_audit_and_phase_budget(self):
    with tempfile.TemporaryDirectory() as td:
      d = pathlib.Path(td)
      good_zip = d / "submission_good.zip"
      with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("calc.json", '{"load_kn": 120.5}')
        zf.writestr("schedule.csv", "id,val\n1,10\n2,20\n")
      self.assertTrue(verify_audit.audit_file(good_zip)["ok"])

      bad_zip = d / "submission_bad.zip"
      with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("broken.json", "{not valid json")
      rep_bad = verify_audit.audit_file(bad_zip)
      self.assertFalse(rep_bad["ok"])
      self.assertEqual(rep_bad["error"], "zip_inner_audit_failed")

      fake_docx = d / "fake_memo.docx"
      fake_docx.write_text("# Markdown masquerading as docx\n", encoding="utf-8")
      rep_fake_docx = verify_audit.audit_file(fake_docx)
      self.assertFalse(rep_fake_docx["ok"])
      self.assertEqual(rep_fake_docx["error"], "docx_not_valid_zip")

      real_docx = d / "valid_memo.docx"
      with zipfile.ZipFile(real_docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            "<w:document><w:body><w:p><w:r><w:t>Verified Engineering Memo</w:t></w:r></w:p></w:body></w:document>",
        )
      self.assertTrue(verify_audit.audit_file(real_docx)["ok"])

    # Verify Phase A wall-clock budget reservation
    self.assertEqual(harness.compute_phase_a_stop_before(300), harness.STOP_BEFORE_SEC)
    self.assertEqual(harness.compute_phase_a_stop_before(1800), 450)
    self.assertEqual(harness.compute_phase_a_stop_before(21600), 2700)

  def test_harness_install_verifiers(self):
    written: dict[str, bytes] = {}
    execs: list[str] = []

    class FakeSession:
      async def exec(self, cmd: str, timeout_sec: int = 10):
        execs.append(cmd)
        return {"output": ""}

      async def write_file(self, path: str, data: bytes | str):
        written[path] = data if isinstance(data, bytes) else data.encode()
        return len(written[path])

      async def log(self, text: str):
        pass

    asyncio.run(harness.install_verifiers(FakeSession()))
    self.assertEqual(len(written), 4)
    for fname in harness.VERIFIER_FILES:
      self.assertIn(f"/tmp/ple_verifiers/{fname}", written)
      self.assertGreater(len(written[f"/tmp/ple_verifiers/{fname}"]), 500)


if __name__ == "__main__":
  unittest.main()
