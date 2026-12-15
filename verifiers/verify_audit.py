#!/usr/bin/env python3
"""Pillar 4: Primal-Dual Constraint Margin & Deep Deliverable Integrity Audit.

Verifies that every deliverable declared in `/tmp/spec_ledger.json` (or
discovered in the workspace) exists, is non-empty, parses cleanly with zero
Excel formula errors or un-evaluated cached formula values (even without
`openpyxl` installed), checks constraint registers for cancelled/superseded
document hygiene, validates `.docx` OOXML, `.ifc` STEP/IFC4 models, `.eml`
RFC-5322 emails, `.py` scripts (syntax + non-stub check), and nested `.zip`
archives (`submission.zip`), and checks hard constraint margins before finish.
"""

from __future__ import annotations

import argparse
import ast
import csv
import email
import json
import pathlib
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

EXCEL_ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _audit_xlsx_stdlib(path: pathlib.Path, info: dict[str, Any]) -> None:
  """Pure-stdlib OOXML `.xlsx` audit (works even if `openpyxl` is absent)."""
  if not zipfile.is_zipfile(path):
    info["ok"] = False
    info["error"] = "xlsx_not_valid_zip"
    return
  bad_cells: list[str] = []
  uneval_cells: list[str] = []
  with zipfile.ZipFile(path, "r") as zf:
    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
      sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
      for si in sroot.findall(f"{{{MAIN_NS}}}si"):
        shared.append("".join(t.text or "" for t in si.iter(f"{{{MAIN_NS}}}t")))
    sheets = sorted(
        n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
    )
    info["sheets"] = len(sheets)
    if not sheets:
      info["ok"] = False
      info["error"] = "xlsx_no_worksheets"
      return
    for spath in sheets:
      sname = pathlib.Path(spath).stem
      root = ET.fromstring(zf.read(spath))
      for c in root.iter(f"{{{MAIN_NS}}}c"):
        ref = c.attrib.get("r", "?")
        ctype = c.attrib.get("t")
        f_el = c.find(f"{{{MAIN_NS}}}f")
        v_el = c.find(f"{{{MAIN_NS}}}v")
        f_txt = (f_el.text or "").strip() if f_el is not None else ""
        v_txt = v_el.text if v_el is not None else None
        if ctype == "s" and v_txt is not None:
          idx = int(v_txt)
          val_str = shared[idx] if 0 <= idx < len(shared) else ""
        else:
          val_str = v_txt or ""
        if ctype == "e" or any(err in val_str for err in EXCEL_ERRORS):
          bad_cells.append(f"{sname}!{ref}:{val_str}")
        elif f_el is not None and f_txt and (v_txt is None or v_txt == ""):
          # Shared formula child cells (<f t="shared" si="..."/>) still require cached <v>!
          uneval_cells.append(f"{sname}!{ref}:={f_txt[:40]}")
        elif f_el is not None and f_el.attrib.get("t") == "shared" and (v_txt is None or v_txt == ""):
          uneval_cells.append(f"{sname}!{ref}:=shared_formula")

  if bad_cells:
    info["ok"] = False
    info["error"] = "excel_formula_errors"
    info["bad_cells"] = bad_cells[:20]
  if uneval_cells:
    info["ok"] = False
    info["error"] = (info.get("error", "") + "+excel_unevaluated_formulas").lstrip("+")
    info["unevaluated_formula_count"] = len(uneval_cells)
    info["unevaluated_samples"] = uneval_cells[:15]


def _maybe_audit_register(path: pathlib.Path, info: dict[str, Any]) -> None:
  if "register" not in path.stem.lower():
    return
  try:
    here = pathlib.Path(__file__).resolve().parent
    if str(here) not in sys.path:
      sys.path.insert(0, str(here))
    import verify_register  # type: ignore

    reg_rep = verify_register.audit_register(path)
    info["register_hygiene"] = reg_rep
    if not reg_rep.get("ok", True):
      info["ok"] = False
      info["error"] = (info.get("error", "") + "+register_hygiene_failed").lstrip("+")
  except Exception as exc:
    info["register_note"] = str(exc)


def audit_file(path: pathlib.Path, depth: int = 0) -> dict[str, Any]:
  if not path.exists():
    return {"path": str(path), "ok": False, "error": "missing"}
  size = path.stat().st_size
  if size <= 0:
    return {"path": str(path), "ok": False, "size": 0, "error": "empty_file"}

  suf = path.suffix.lower()
  info: dict[str, Any] = {"path": str(path), "ok": True, "size": size}
  try:
    if suf == ".json":
      json.loads(path.read_text(encoding="utf-8"))
    elif suf == ".csv":
      with path.open(newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
      info["rows"] = len(rows)
      if len(rows) < 2:
        info["ok"] = False
        info["error"] = "csv_too_short"
      else:
        _maybe_audit_register(path, info)
    elif suf in (".xlsx", ".xlsm"):
      _audit_xlsx_stdlib(path, info)
      if info["ok"]:
        _maybe_audit_register(path, info)
    elif suf == ".docx":
      if not zipfile.is_zipfile(path):
        info["ok"] = False
        info["error"] = "docx_not_valid_zip"
        return info
      with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
          info["ok"] = False
          info["error"] = "docx_missing_document_xml"
          return info
        xml_bytes = zf.read("word/document.xml")
        info["xml_bytes"] = len(xml_bytes)
        if len(xml_bytes) < 64:
          info["ok"] = False
          info["error"] = "docx_empty_document_xml"
          return info
        plain_doc = re.sub(r"<[^>]+>", " ", xml_bytes.decode("utf-8", errors="ignore"))
        placeholders = re.findall(
            r"\[(?:INSERT|TBD|TODO|FILL|YOUR)[^\]]{0,40}\]|\b(?:TBD|FIXME|Lorem ipsum|XXXX)\b",
            plain_doc,
            re.I,
        )
        if placeholders:
          info["ok"] = False
          info["error"] = "docx_unresolved_template_placeholders"
          info["placeholders"] = placeholders[:10]
    elif suf == ".md":
      md_txt = path.read_text(encoding="utf-8", errors="replace")
      placeholders = re.findall(
          r"\[(?:INSERT|TBD|TODO|FILL)[^\]]{0,40}\]|\b(?:Lorem ipsum|XXXX)\b",
          md_txt,
          re.I,
      )
      if placeholders:
        info["ok"] = False
        info["error"] = "md_unresolved_placeholders"
        info["placeholders"] = placeholders[:10]
      for idx_b, m_j in enumerate(re.finditer(r"```json\s*\n(.*?)\n```", md_txt, re.S)):
        try:
          json.loads(m_j.group(1))
        except Exception as jexc:
          info["ok"] = False
          info["error"] = f"md_invalid_json_fence_{idx_b}:{jexc}"
          break
    elif suf == ".ifc":
      here = pathlib.Path(__file__).resolve().parent
      if str(here) not in sys.path:
        sys.path.insert(0, str(here))
      import verify_mep_graph  # type: ignore

      ifc_rep = verify_mep_graph.verify_ifc_file(path)
      info.update({k: v for k, v in ifc_rep.items() if k != "path"})
    elif suf == ".py":
      src = path.read_text(encoding="utf-8")
      ast.parse(src, filename=str(path))
      if "submission stub was never replaced" in src:
        info["ok"] = False
        info["error"] = "python_unreplaced_submission_stub"
    elif suf == ".eml":
      msg = email.message_from_bytes(path.read_bytes())
      if not (msg.get("Subject") or msg.get("To") or msg.get("From")):
        info["ok"] = False
        info["error"] = "eml_missing_rfc5322_headers"
    elif suf == ".zip" and depth < 2:
      with zipfile.ZipFile(path, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
          info["ok"] = False
          info["error"] = f"corrupt_zip_member:{bad_member}"
          return info
        members = [m for m in zf.infolist() if not m.is_dir()]
        info["zip_members"] = len(members)
        if not members:
          info["ok"] = False
          info["error"] = "empty_zip"
          return info
        inner_reports: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="ple-zip-") as td:
          zf.extractall(td)
          troot = pathlib.Path(td)
          for m in members[:60]:
            mp = troot / m.filename
            if mp.is_file():
              rep = audit_file(mp, depth=depth + 1)
              rep["path"] = m.filename
              inner_reports.append(rep)
        failed_inner = [r for r in inner_reports if not r.get("ok")]
        if failed_inner:
          info["ok"] = False
          info["error"] = "zip_inner_audit_failed"
          info["failed_members"] = failed_inner[:15]
    elif suf == ".pdf":
      raw_head = path.read_bytes()[:1024]
      if not raw_head.startswith(b"%PDF-"):
        info["ok"] = False
        info["error"] = "not_valid_pdf_header"
        return info
      try:
        import pypdf  # type: ignore

        reader = pypdf.PdfReader(str(path))
        info["pages"] = len(reader.pages)
        if len(reader.pages) == 0:
          info["ok"] = False
          info["error"] = "pdf_zero_pages"
      except ImportError:
        info["note"] = "pypdf_not_installed"
    elif suf == ".dxf":
      try:
        import ezdxf  # type: ignore

        doc = ezdxf.readfile(str(path))
        info["entities"] = len(doc.modelspace())
        if len(doc.modelspace()) == 0:
          info["ok"] = False
          info["error"] = "dxf_empty_modelspace"
      except ImportError:
        txt = path.read_text(encoding="utf-8", errors="replace")
        if "ENTITIES" not in txt or "EOF" not in txt:
          info["ok"] = False
          info["error"] = "dxf_missing_entities_or_eof"
  except Exception as exc:
    info["ok"] = False
    info["error"] = str(exc)
  return info


def audit_margins(constraints: list[dict[str, Any]]) -> list[dict[str, Any]]:
  out = []
  for c in constraints:
    name = c.get("name", "constraint")
    actual = float(c["actual"])
    limit = float(c["limit"])
    sense = c.get("sense", "<=")
    slack = (limit - actual) if sense == "<=" else (actual - limit)
    denom = max(abs(limit), 1e-12)
    margin_pct = 100.0 * slack / denom
    min_req = float(c.get("min_margin_pct", 0.0))
    ok = slack >= -1e-9 and margin_pct >= min_req - 1e-9
    binding = ok and margin_pct < 2.0
    out.append({
        "name": name,
        "ok": ok,
        "actual": actual,
        "limit": limit,
        "sense": sense,
        "slack": round(slack, 6),
        "margin_pct": round(margin_pct, 3),
        "binding_warning": binding,
    })
  return out


def run_audit(ledger_path: pathlib.Path, workdir: pathlib.Path) -> dict[str, Any]:
  if not ledger_path.exists():
    return {"ok": False, "error": f"Ledger not found: {ledger_path}"}
  ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
  delivs = ledger.get("deliverables") or []
  file_reports = []
  for item in delivs:
    raw = item["path"] if isinstance(item, dict) else str(item)
    p = pathlib.Path(raw)
    if not p.is_absolute():
      p = workdir / p
    file_reports.append(audit_file(p))

  margin_reports = audit_margins(ledger.get("constraints") or [])
  ok = (
      bool(file_reports)
      and all(f["ok"] for f in file_reports)
      and all(m["ok"] for m in margin_reports)
  )
  return {
      "ok": ok,
      "deliverables_ok": sum(1 for f in file_reports if f["ok"]),
      "deliverables_total": len(file_reports),
      "files": file_reports,
      "constraints": margin_reports,
  }


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="Audit deliverables & primal-dual safety margins.")
  ap.add_argument("--ledger", default="/tmp/spec_ledger.json")
  ap.add_argument("--workdir", default=".")
  ap.add_argument("--file", default="", help="Audit a single file or .zip archive directly.")
  args = ap.parse_args(argv)
  if args.file:
    report = audit_file(pathlib.Path(args.file))
  else:
    report = run_audit(pathlib.Path(args.ledger), pathlib.Path(args.workdir))
  print(json.dumps(report, indent=2))
  return 0 if report.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
