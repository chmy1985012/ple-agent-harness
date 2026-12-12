#!/usr/bin/env python3
"""Constraint Register Precision & Hard-Gate Hygiene Verifier.

Why this exists:
  In PLE blind-variant tasks (`foundation-strategy`, `wind-diaphragm-shear`,
  `seismic-diaphragm-shear`, `roof-deck-design`, `eor-review-corrections`,
  `lv-cable-sizing`, `cooling-water-flush-plan`, `heat-rejection-life-cycle-cost`),
  60% of the score is gated by `G = 1` or `h^4` over satisfied-AND-registered
  HARD requirement families, and registers face three strict grading rules:
    1. Row truncation cap: Only the first N rows (often 96 or 150) are read.
       HARD requirement rows placed past the cap count as unregistered!
    2. Cancelled / Superseded document penalty: Citing a CANCELLED, SUPERSEDED,
       WITHDRAWN, or non-governing document as active reduces precision; if
       precision drops below 0.60 (or 0.30), the ENTIRE register is voided!
    3. Atomic numeric value rule: Where graders compare numbers in `value`
       against the cited clause, stuffing prose with extraneous numbers into
       `value` triggers false contradictions that sink register precision.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import pathlib
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
SUPERSEDED_RE = re.compile(
    r"(?<![A-Za-z])(cancelled|canceled|superseded|withdrawn|obsolete|void|replaced)(?![A-Za-z])",
    re.I,
)
SET_ASIDE_RE = re.compile(
    r"\b(set aside|not used|excluded|rejected|superseded|cancelled|canceled|"
    r"withdrawn|not governing|do not use|retained for record)\b",
    re.I,
)
NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])-?\d+(?:\.\d+)?(?![A-Za-z0-9_])")


def _read_xlsx_rows_stdlib(data: bytes) -> list[list[str]]:
  with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
      sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
      for si in sroot.findall(f"{{{MAIN_NS}}}si"):
        shared.append("".join(t.text or "" for t in si.iter(f"{{{MAIN_NS}}}t")))
    sheets = sorted(
        n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
    )
    if not sheets:
      return []
    root = ET.fromstring(zf.read(sheets[0]))
    rows_out: list[list[str]] = []
    for row_el in root.iter(f"{{{MAIN_NS}}}row"):
      vals: list[str] = []
      for c in row_el.findall(f"{{{MAIN_NS}}}c"):
        ref = c.attrib.get("r", "")
        m = re.match(r"([A-Za-z]+)", ref)
        col_idx = 0
        if m:
          for ch in m.group(1).upper():
            col_idx = col_idx * 26 + (ord(ch) - 64)
        while col_idx > len(vals) + 1:
          vals.append("")
        ctype = c.attrib.get("t")
        v_el = c.find(f"{{{MAIN_NS}}}v")
        is_el = c.find(f"{{{MAIN_NS}}}is")
        txt = ""
        if ctype == "s" and v_el is not None and v_el.text is not None:
          idx = int(v_el.text)
          txt = shared[idx] if 0 <= idx < len(shared) else ""
        elif ctype == "inlineStr" and is_el is not None:
          txt = "".join(t.text or "" for t in is_el.iter(f"{{{MAIN_NS}}}t"))
        elif v_el is not None and v_el.text is not None:
          txt = v_el.text
        vals.append(txt.strip())
      if any(vals):
        rows_out.append(vals)
    return rows_out


def load_register_rows(path: pathlib.Path) -> list[dict[str, str]]:
  suf = path.suffix.lower()
  if suf == ".csv":
    with path.open(newline="", encoding="utf-8-sig") as f:
      raw_rows = list(csv.reader(f))
  elif suf in (".xlsx", ".xlsm"):
    raw_rows = _read_xlsx_rows_stdlib(path.read_bytes())
  else:
    raise ValueError(f"Unsupported register format: {path}")
  if not raw_rows:
    return []
  headers = [h.strip().lower() or f"col_{i}" for i, h in enumerate(raw_rows[0])]
  out: list[dict[str, str]] = []
  for r in raw_rows[1:]:
    if not any(str(x).strip() for x in r):
      continue
    padded = list(r) + [""] * max(0, len(headers) - len(r))
    out.append({headers[i]: str(padded[i]).strip() for i in range(len(headers))})
  return out


def _pick_col(headers: set[str], candidates: tuple[str, ...]) -> str | None:
  for c in candidates:
    if c in headers:
      return c
  for h in headers:
    if any(c in h for c in candidates):
      return h
  return None


def audit_register(
    path: pathlib.Path, max_rows: int = 150, strict_cap: int = 96
) -> dict[str, Any]:
  if not path.is_file():
    return {"ok": False, "path": str(path), "error": "missing"}
  rows = load_register_rows(path)
  if not rows:
    return {"ok": False, "path": str(path), "error": "empty_register"}

  headers = set(rows[0].keys())
  doc_col = _pick_col(headers, ("document", "doc", "source", "authority"))
  clause_col = _pick_col(headers, ("clause", "section", "ref"))
  val_col = _pick_col(headers, ("value", "val", "limit"))
  kind_col = _pick_col(headers, ("kind", "hard/soft", "severity", "type"))
  res_col = _pick_col(headers, ("resolution", "applied_as", "how_satisfied", "notes"))

  unmarked_superseded: list[dict[str, Any]] = []
  empty_citations: list[int] = []
  hard_after_cap: list[int] = []
  noisy_value_rows: list[dict[str, Any]] = []
  duplicate_citations: list[str] = []
  seen_pairs: set[tuple[str, str, str]] = set()

  for idx, r in enumerate(rows, start=1):
    doc = r.get(doc_col, "") if doc_col else ""
    clause = r.get(clause_col, "") if clause_col else ""
    val = r.get(val_col, "") if val_col else ""
    kind = (r.get(kind_col, "") if kind_col else "").upper()
    res = r.get(res_col, "") if res_col else ""

    if doc_col and not doc:
      empty_citations.append(idx)
    if clause_col and not clause:
      empty_citations.append(idx)

    # 1. Cancelled / Superseded document cited as live without set-aside resolution
    if doc and SUPERSEDED_RE.search(doc):
      combined_note = f"{res} {val} {r.get('requirement', '')}"
      if not SET_ASIDE_RE.search(combined_note):
        unmarked_superseded.append({"row": idx, "document": doc, "clause": clause})

    # 2. HARD requirements placed after row-truncation cap (96 or max_rows)
    if "HARD" in kind and idx > strict_cap:
      hard_after_cap.append(idx)

    # 3. Value cell hygiene: warn if >4 separate numbers are packed into one value cell
    if val:
      nums = NUM_TOKEN_RE.findall(val)
      if len(nums) > 4 and len(val) > 50:
        noisy_value_rows.append({"row": idx, "num_count": len(nums), "value": val[:80]})

    sig = (doc.lower(), clause.lower(), val.lower())
    if doc and clause and sig in seen_pairs:
      duplicate_citations.append(f"row {idx}: {doc} :: {clause}")
    seen_pairs.add(sig)

  warnings: list[str] = []
  if len(rows) > max_rows:
    warnings.append(
        f"register has {len(rows)} rows (> {max_rows} cap); trailing rows may be ignored by grader"
    )
  if hard_after_cap:
    warnings.append(
        f"{len(hard_after_cap)} HARD rows sit past row {strict_cap} (put HARD governing rows first)"
    )
  if noisy_value_rows:
    warnings.append(
        f"{len(noisy_value_rows)} rows pack >4 numbers into `value` (keep `value` atomic per clause)"
    )
  if duplicate_citations:
    warnings.append(f"{len(duplicate_citations)} duplicate (document, clause, value) rows")

  # Hard failures that risk voiding register precision (<0.60)
  ok = (len(unmarked_superseded) == 0) and (len(empty_citations) == 0)
  return {
      "ok": ok,
      "path": str(path),
      "row_count": len(rows),
      "unmarked_superseded": unmarked_superseded[:15],
      "empty_citation_rows": sorted(set(empty_citations))[:20],
      "hard_rows_past_96": hard_after_cap[:20],
      "noisy_value_samples": noisy_value_rows[:10],
      "warnings": warnings,
  }


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="Audit constraint_register precision & hygiene.")
  ap.add_argument("register_path")
  ap.add_argument("--max-rows", type=int, default=150)
  ap.add_argument("--strict-cap", type=int, default=96)
  args = ap.parse_args(argv)
  rep = audit_register(
      pathlib.Path(args.register_path),
      max_rows=args.max_rows,
      strict_cap=args.strict_cap,
  )
  print(json.dumps(rep, indent=2))
  return 0 if rep.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
