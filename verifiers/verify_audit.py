#!/usr/bin/env python3
"""Pillar 4: Primal-Dual Constraint Margin & Deliverable Integrity Audit.

Verifies that every deliverable declared in `/tmp/spec_ledger.json` exists, is
non-empty, parses cleanly with zero Excel formula errors, and checks hard
constraint margins / tight binding constraints before termination.
"""

from __future__ import annotations

import argparse
import csv
import json
import pathlib
import sys
from typing import Any

EXCEL_ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")


def audit_file(path: pathlib.Path) -> dict[str, Any]:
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
    elif suf in (".xlsx", ".xlsm"):
      try:
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(path, data_only=True)
        bad_cells = []
        for sname in wb.sheetnames:
          ws = wb[sname]
          for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
            for c_idx, val in enumerate(row, 1):
              if isinstance(val, str) and any(err in val for err in EXCEL_ERRORS):
                bad_cells.append(f"{sname}!R{r_idx}C{c_idx}:{val}")
        info["sheets"] = len(wb.sheetnames)
        if bad_cells:
          info["ok"] = False
          info["error"] = "excel_formula_errors"
          info["bad_cells"] = bad_cells[:20]
      except ImportError:
        info["note"] = "openpyxl_not_installed"
    elif suf == ".pdf":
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
        info["note"] = "ezdxf_not_installed"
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
  args = ap.parse_args(argv)
  report = run_audit(pathlib.Path(args.ledger), pathlib.Path(args.workdir))
  print(json.dumps(report, indent=2))
  return 0 if report.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
