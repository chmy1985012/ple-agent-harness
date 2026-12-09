#!/usr/bin/env python3
"""Pillar 1: Declarative Predicate Specification Ledger verifier.

Validates `/tmp/spec_ledger.json` and evaluates declarative boolean predicates
over CSV/JSON/Excel engineering tables so compliance checks are deterministic
rather than error-prone manual enumeration.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import pathlib
import re
import sys
from typing import Any


def _to_float(val: Any) -> float | None:
  if val is None or isinstance(val, bool):
    return None
  if isinstance(val, (int, float)):
    return float(val) if math.isfinite(float(val)) else None
  s = str(val).strip().replace(",", "")
  try:
    v = float(s)
    return v if math.isfinite(v) else None
  except ValueError:
    return None


def _eval_op(actual: Any, op: str, expected: Any) -> bool:
  if op == "non_empty":
    return actual is not None and str(actual).strip() != ""
  if op == "eq":
    af, ef = _to_float(actual), _to_float(expected)
    if af is not None and ef is not None:
      return math.isclose(af, ef, rel_tol=1e-6, abs_tol=1e-9)
    return str(actual).strip() == str(expected).strip()
  if op == "ne":
    return not _eval_op(actual, "eq", expected)
  if op in ("lt", "le", "gt", "ge"):
    af, ef = _to_float(actual), _to_float(expected)
    if af is None or ef is None:
      return False
    if op == "lt":
      return af < ef
    if op == "le":
      return af <= ef + 1e-12
    if op == "gt":
      return af > ef
    return af >= ef - 1e-12
  if op == "in":
    return str(actual).strip() in {str(x).strip() for x in (expected or [])}
  if op == "not_in":
    return str(actual).strip() not in {str(x).strip() for x in (expected or [])}
  if op == "contains":
    return str(expected) in str(actual or "")
  if op == "regex":
    return re.search(str(expected), str(actual or "")) is not None
  raise ValueError(f"Unsupported predicate operator: {op}")


def load_rows(path: pathlib.Path, sheet: str | None = None) -> list[dict[str, Any]]:
  suf = path.suffix.lower()
  if suf == ".csv":
    with path.open(newline="", encoding="utf-8-sig") as f:
      return list(csv.DictReader(f))
  if suf == ".json":
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
      return [r if isinstance(r, dict) else {"value": r} for r in data]
    if isinstance(data, dict):
      return [data]
    return [{"value": data}]
  if suf in (".xlsx", ".xlsm"):
    import openpyxl  # type: ignore

    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
      return []
    headers = [str(h).strip() if h is not None else f"col_{i}" for i, h in enumerate(rows[0])]
    return [dict(zip(headers, r)) for r in rows[1:] if any(c is not None for c in r)]
  raise ValueError(f"Unsupported table format: {path}")


def evaluate_predicate(pred: dict[str, Any], base_dir: pathlib.Path) -> dict[str, Any]:
  name = pred.get("name", "unnamed_predicate")
  src = pathlib.Path(pred["source"])
  if not src.is_absolute():
    src = base_dir / src
  if not src.exists():
    return {"name": name, "passed": False, "error": f"Source not found: {src}"}
  try:
    rows = load_rows(src, pred.get("sheet"))
  except Exception as exc:
    return {"name": name, "passed": False, "error": str(exc)}

  # Optional row filter
  filt = pred.get("where")
  if isinstance(filt, dict):
    rows = [
        r for r in rows
        if _eval_op(r.get(filt["field"]), filt.get("op", "eq"), filt.get("value"))
    ]

  field = pred["field"]
  op = pred["op"]
  expected = pred.get("value")
  quantifier = pred.get("quantifier", "all")

  matches = [i for i, r in enumerate(rows) if _eval_op(r.get(field), op, expected)]
  failures = [i for i in range(len(rows)) if i not in set(matches)]

  if quantifier == "all":
    passed = len(rows) > 0 and len(failures) == 0
  elif quantifier == "any":
    passed = len(matches) > 0
  elif quantifier == "count_ge":
    passed = len(matches) >= int(pred.get("count", 1))
  elif quantifier == "count_eq":
    passed = len(matches) == int(pred.get("count", 0))
  else:
    return {"name": name, "passed": False, "error": f"Unknown quantifier: {quantifier}"}

  return {
      "name": name,
      "passed": passed,
      "rows_checked": len(rows),
      "matched": len(matches),
      "failed_indices": failures[:20],
  }


def verify_ledger(ledger_path: pathlib.Path, base_dir: pathlib.Path) -> dict[str, Any]:
  if not ledger_path.exists():
    return {"ok": False, "error": f"Ledger not found: {ledger_path}"}
  ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
  deliverables = ledger.get("deliverables") or []
  predicates = ledger.get("predicates") or []
  results = [evaluate_predicate(p, base_dir) for p in predicates]
  all_ok = bool(deliverables) and all(r.get("passed") for r in results)
  return {
      "ok": all_ok,
      "deliverables_declared": len(deliverables),
      "predicates_checked": len(results),
      "predicates_passed": sum(1 for r in results if r.get("passed")),
      "results": results,
  }


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="Verify declarative predicate ledger.")
  ap.add_argument("--ledger", default="/tmp/spec_ledger.json")
  ap.add_argument("--workdir", default=".")
  args = ap.parse_args(argv)
  report = verify_ledger(pathlib.Path(args.ledger), pathlib.Path(args.workdir))
  print(json.dumps(report, indent=2))
  return 0 if report.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
