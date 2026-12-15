"""Comprehensive unit & regression tests for all 6 deterministic PLE v3 verification modules & harness."""

from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import sys
import tempfile
import unittest
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "verifiers"))

import harness  # noqa: E402
import verify_audit  # noqa: E402
import verify_excel  # noqa: E402
import verify_ledger  # noqa: E402
import verify_mep_graph  # noqa: E402
import verify_optimize  # noqa: E402
import verify_physics  # noqa: E402
import verify_register  # noqa: E402


def _make_minimal_ooxml_xlsx(path: pathlib.Path) -> None:
  """Writes a valid 2-sheet OOXML .xlsx with uncached formulas (zero external deps)."""
  content_types = (
      '<?xml version="1.0" encoding="UTF-8"?>'
      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
      '<Default Extension="xml" ContentType="application/xml"/>'
      '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
      '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
      '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
      "</Types>"
  )
  wb_xml = (
      '<?xml version="1.0" encoding="UTF-8"?>'
      '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
      'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
      "<sheets>"
      '<sheet name="Markups" sheetId="1" r:id="rId1"/>'
      '<sheet name="Alternatives" sheetId="2" r:id="rId2"/>'
      "</sheets></workbook>"
  )
  wb_rels = (
      '<?xml version="1.0" encoding="UTF-8"?>'
      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
      '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
      '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
      "</Relationships>"
  )
  sheet1 = (
      '<?xml version="1.0" encoding="UTF-8"?>'
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
      "<sheetData>"
      '<row r="2"><c r="B2"><v>15</v></c></row>'
      "</sheetData></worksheet>"
  )
  sheet2 = (
      '<?xml version="1.0" encoding="UTF-8"?>'
      '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
      "<sheetData>"
      '<row r="2">'
      '<c r="A2"><v>100</v></c>'
      '<c r="B2"><v>200</v></c>'
      '<c r="C2"><f>SUM(A2:B2)</f></c>'
      '<c r="D2"><f>ROUND(C2*(1+Markups!$B$2/100),2)</f></c>'
      '<c r="E2"><f>IF(D2&gt;340,MAX(A2,D2),0)</f></c>'
      "</row></sheetData></worksheet>"
  )
  with zipfile.ZipFile(path, "w") as zf:
    zf.writestr("[Content_Types].xml", content_types)
    zf.writestr("xl/workbook.xml", wb_xml)
    zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
    zf.writestr("xl/worksheets/sheet1.xml", sheet1)
    zf.writestr("xl/worksheets/sheet2.xml", sheet2)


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

  def test_pillar3_mep_graph_solid_joints_astar_and_ifc(self):
    # 1. Centerline routing backward compatibility
    clean = {
        "min_clearance": 0.15,
        "segments": [
            {"id": "cw1", "system": "CW", "p0": [0, 0, 3], "p1": [10, 0, 3], "radius": 0.1},
            {"id": "cw2", "system": "CW", "p0": [10, 0, 3], "p1": [10, 5, 3], "radius": 0.1},
            {"id": "el1", "system": "ELEC", "p0": [0, 2, 3.6], "p1": [10, 2, 3.6], "radius": 0.1},
        ],
        "obstacles": [{"id": "col1", "min": [4, 4, 0], "max": [5, 5, 4]}],
        "networks": [{"system": "CW", "source": [0, 0, 3], "sinks": [[10, 5, 3]]}],
    }
    self.assertTrue(verify_mep_graph.verify_routing(clean)["ok"])

    # 2. 3D Extruded solid T-junction overlap (>2 mm) caught & fixed by trim_orthogonal_joints
    t_junc_spec = {
        "check_solids": True,
        "max_solid_overlap": 2.0,
        "segments": [
            {"id": "ct_main", "system": "CT", "p0": [0, 9900, 2800], "p1": [17100, 9900, 2800], "width": 683, "height": 127},
            {"id": "ct_branch", "system": "CT", "p0": [1800, 9900, 2800], "p1": [1800, 5000, 2800], "width": 683, "height": 127},
            {"id": "bw_main", "system": "BW", "p0": [0, 10800, 2800], "p1": [17100, 10800, 2800], "width": 128, "height": 147},
        ],
        "single_axis_separations": [
            {"system_a": "CT", "system_b": "BW", "min_separation": 300.0},
        ],
        "networks": [
            {"system": "CT", "source": [0, 9900, 2800], "sinks": [[1800, 5000, 2800]]},
        ],
    }
    rep_untrimmed = verify_mep_graph.verify_routing(t_junc_spec)
    self.assertFalse(rep_untrimmed["ok"])
    self.assertEqual(len(rep_untrimmed["solid_overlaps"]), 1)

    t_junc_spec["segments"] = verify_mep_graph.trim_orthogonal_joints(t_junc_spec["segments"])
    rep_trimmed = verify_mep_graph.verify_routing(t_junc_spec)
    self.assertTrue(rep_trimmed["ok"], rep_trimmed)

    # 3. 3D Orthogonal A* multi-sink router around obstacle
    astar_prob = {
        "grid_step": 500.0,
        "bounds": {"min": [0, 0, 2500], "max": [5000, 4000, 3000]},
        "obstacles": [{"id": "col", "min": [1800, -100, 0], "max": [2700, 2200, 3600]}],
        "services": [
            {
                "system": "CT",
                "width": 400.0,
                "height": 120.0,
                "source": [0, 1000, 2500],
                "sinks": [[4500, 1000, 2500], [4500, 3000, 2500]],
            }
        ],
    }
    routed = verify_mep_graph.route_3d_astar(astar_prob)
    self.assertTrue(routed["ok"], routed)
    check_routed = verify_mep_graph.verify_routing({
        "check_solids": True,
        "max_solid_overlap": 2.0,
        "segments": routed["segments"],
        "obstacles": astar_prob["obstacles"],
        "networks": [{"system": "CT", "source": [0, 1000, 2500], "sinks": [[4500, 1000, 2500], [4500, 3000, 2500]], "sink_reach_tol": 300.0}],
    })
    self.assertTrue(check_routed["ok"], check_routed)

    # 4. IFC4 unit-scale bug detection (metres written into MILLI METRE project)
    with tempfile.TemporaryDirectory() as td:
      bad_ifc = pathlib.Path(td) / "bad_scale.ifc"
      bad_ifc.write_text(
          "ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\nDATA;\n"
          "#2=IFCSIUNIT(*,.LENGTHUNIT.,.MILLI.,.METRE.);\n"
          "#6=IFCCARTESIANPOINT((12.4,9.9,2.8));\nENDSEC;\nEND-ISO-10303-21;\n",
          encoding="utf-8",
      )
      rep_ifc = verify_mep_graph.verify_ifc_file(bad_ifc)
      self.assertFalse(rep_ifc["ok"])
      self.assertEqual(rep_ifc["error"], "ifc_unit_scale_bug_metres_written_in_mm_project")

  def test_excel_ooxml_formula_cache_populator(self):
    with tempfile.TemporaryDirectory() as td:
      d = pathlib.Path(td)
      xlsx = d / "calc.xlsx"
      _make_minimal_ooxml_xlsx(xlsx)

      # Before cache population: audit detects 3 unevaluated formulas
      before = verify_audit.audit_file(xlsx)
      self.assertFalse(before["ok"])
      self.assertEqual(before["unevaluated_formula_count"], 3)

      # Populate caches inside a submission.zip wrapper
      zpath = d / "submission.zip"
      with zipfile.ZipFile(zpath, "w") as zf:
        zf.write(xlsx, arcname="calc.xlsx")
      pop_rep = verify_excel.populate_path(zpath, inplace=True)
      self.assertTrue(pop_rep["ok"], pop_rep)
      self.assertTrue(pop_rep["updated_on_disk"])

      after = verify_audit.audit_file(zpath)
      self.assertTrue(after["ok"], after)

  def test_register_hygiene_verifier(self):
    with tempfile.TemporaryDirectory() as td:
      d = pathlib.Path(td)
      bad_reg = d / "constraint_register.csv"
      bad_reg.write_text(
          "req_id,document,clause,value,kind,resolution\n"
          "R1,UFC_3-220-01N_2005_CANCELLED.pdf,3.1,3000,HARD,Applied directly\n",
          encoding="utf-8",
      )
      rep_bad = verify_audit.audit_file(bad_reg)
      self.assertFalse(rep_bad["ok"])
      self.assertIn("register_hygiene_failed", rep_bad["error"])

      good_reg = d / "constraint_register.csv"
      good_reg.write_text(
          "req_id,document,clause,value,kind,resolution\n"
          "R1,UFC_3-220-01_2012_c3.pdf,3.1,3000,HARD,Governing bearing FS\n"
          "R2,UFC_3-220-01N_2005_CANCELLED.pdf,1.0,0,SOFT,Cancelled predecessor set aside and not used\n",
          encoding="utf-8",
      )
      rep_good = verify_audit.audit_file(good_reg)
      self.assertTrue(rep_good["ok"], rep_good)

  def test_pillar4_audit_deliverables_stubs_and_margins(self):
    with tempfile.TemporaryDirectory() as td:
      d = pathlib.Path(td)
      stub_py = d / "solution.py"
      stub_py.write_text(
          'raise SystemExit("dc_model submission stub was never replaced: no model was authored.")\n',
          encoding="utf-8",
      )
      self.assertEqual(verify_audit.audit_file(stub_py)["error"], "python_unreplaced_submission_stub")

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

  def test_harness_v3_configuration_and_verifiers(self):
    self.assertEqual(harness.thinking_level("claude-opus-5-5"), "max")
    self.assertEqual(harness.thinking_level("glm-5.2"), "max")
    self.assertEqual(harness.thinking_level("gemini-4-neon"), "high")
    self.assertEqual(harness.thinking_level("gemini-4-carbon"), "high")
    self.assertIn("image", harness.UNKNOWN_MODEL["input"])
    self.assertGreaterEqual(harness.UNKNOWN_MODEL["contextWindow"], 1_000_000)
    self.assertEqual(harness.SETTINGS["httpIdleTimeoutMs"], 3_600_000)
    self.assertEqual(harness.SETTINGS["cacheWarming"], "streaming")

    written: dict[str, bytes] = {}

    class FakeSession:
      instruction = "Create a file named `hello.txt`.\n\nDo not create any other files."

      async def exec(self, cmd: str, timeout_sec: int = 10):
        return {"output": ""}

      async def write_file(self, path: str, data: bytes | str):
        written[path] = data if isinstance(data, bytes) else data.encode()
        return len(written[path])

      async def log(self, text: str):
        pass

    s = FakeSession()
    self.assertTrue(harness.is_short_probe_task(s, 600))
    asyncio.run(harness.install_verifiers(s))
    self.assertEqual(len(written), 7)
    for fname in harness.VERIFIER_FILES:
      self.assertIn(f"/tmp/ple_verifiers/{fname}", written)

  def test_module7_optimizer_and_docx_md_audit(self):
    # 1. 20:1 Asymmetric Payoff Law: +1.7% cost ($5.5k on $340k) to eliminate hard risk -> ADOPT_ROBUST_DESIGN
    tr = verify_optimize.evaluate_asymmetric_tradeoff(340_000, 345_500, hard_fail_prob=0.30)
    self.assertEqual(tr["recommendation"], "ADOPT_ROBUST_DESIGN")
    self.assertGreater(tr["expected_obj_robust"], tr["expected_obj_nominal"])

    # 2. Global fixed-charge rig optimization (6 pads, max 3 pads/rig, $45k/rig)
    fc = verify_optimize.solve_fixed_charge({
        "resource": {"name": "RIG", "cost_per_unit": 45000, "max_items_per_unit": 3},
        "items": [
            {"id": "P1", "options": [{"name": "SPREAD", "cost": 120000, "uses_resource": False}, {"name": "PIERS", "cost": 80000, "uses_resource": True}]},
            {"id": "P2", "options": [{"name": "SPREAD", "cost": 130000, "uses_resource": False}, {"name": "PIERS", "cost": 85000, "uses_resource": True}]},
            {"id": "P3", "options": [{"name": "SPREAD", "cost": 35000, "uses_resource": False}, {"name": "PIERS", "cost": 55000, "uses_resource": True}]},
            {"id": "P4", "options": [{"name": "SPREAD", "cost": 60000, "uses_resource": False}, {"name": "PIERS", "cost": 48000, "uses_resource": True}]},
        ],
    })
    self.assertTrue(fc["ok"], fc)
    self.assertEqual(fc["resource_units"], 1)
    # P1(80k)+P2(85k)+P3(35k)+P4(48k) + 1 rig(45k) = 293,000
    self.assertAlmostEqual(fc["total_cost"], 293000.0, places=2)

    # 3. Utilization razor-thin warning (>0.96)
    ut = verify_optimize.audit_utilization_margins([
        {"name": "shear", "demand": 98.0, "capacity": 100.0},
        {"name": "bearing", "demand": 75.0, "capacity": 100.0},
    ])
    self.assertTrue(ut["ok"])
    self.assertEqual(len(ut["razor_thin_warnings"]), 1)

    # 4. DOCX placeholder & Markdown invalid JSON fence detection
    with tempfile.TemporaryDirectory() as td:
      d = pathlib.Path(td)
      bad_docx = d / "memo.docx"
      with zipfile.ZipFile(bad_docx, "w") as zf:
        zf.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>Value: [INSERT VALUE HERE]</w:t></w:r></w:p></w:body></w:document>")
      self.assertEqual(verify_audit.audit_file(bad_docx)["error"], "docx_unresolved_template_placeholders")

      bad_md = d / "design_basis.md"
      bad_md.write_text("```json\n{\"campus\": {\"cost\": 100,}}\n```\n", encoding="utf-8")
      self.assertIn("md_invalid_json_fence", verify_audit.audit_file(bad_md)["error"])

      good_md = d / "design_basis_ok.md"
      good_md.write_text("```json\n{\"campus\": {\"cost\": 100}}\n```\nNarrative text.\n", encoding="utf-8")
      self.assertTrue(verify_audit.audit_file(good_md)["ok"])


if __name__ == "__main__":
  unittest.main()
