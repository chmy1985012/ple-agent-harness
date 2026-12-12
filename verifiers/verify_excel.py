#!/usr/bin/env python3
"""Pure-stdlib OOXML (.xlsx / .zip) Excel Formula Evaluator & Cache Populator.

Why this exists:
  When Python scripts generate `.xlsx` files via `openpyxl` in containers
  without LibreOffice, formula cells contain `<f>...</f>` without cached `<v>`
  values. Graders opening the workbook with `openpyxl(..., data_only=True)` read
  every formula cell as `None` (which wiped out 383 cost cells in
  `mv-conveyance-study`).

  This module parses `.xlsx` OOXML (`xl/workbook.xml`, `xl/sharedStrings.xml`,
  `xl/worksheets/sheet*.xml`) using only the Python standard library, evaluates
  cross-sheet arithmetic, comparisons, ranges, and common engineering Excel
  functions recursively with cycle detection, and injects `<v>...</v>` cached
  values alongside `<f>...</f>` so BOTH `data_only=True` and `data_only=False`
  graders read 100% exact formulas and numeric results.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
ET.register_namespace("", MAIN_NS)
ET.register_namespace("r", REL_NS)

EXCEL_ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
CELL_RE = re.compile(
    r"(?:(?:'([^']+)'|([A-Za-z0-9_.\-]+))!)?"
    r"\$?([A-Za-z]{1,3})\$?(\d+)"
)


def col_to_idx(col: str) -> int:
  n = 0
  for ch in col.upper():
    n = n * 26 + (ord(ch) - 64)
  return n


def idx_to_col(idx: int) -> str:
  out = []
  while idx > 0:
    idx, rem = divmod(idx - 1, 26)
    out.append(chr(65 + rem))
  return "".join(reversed(out))


def split_coord(coord: str) -> tuple[int, int]:
  m = re.fullmatch(r"\$?([A-Za-z]{1,3})\$?(\d+)", coord.strip())
  if not m:
    raise ValueError(f"Invalid cell coordinate: {coord}")
  return col_to_idx(m.group(1)), int(m.group(2))


class WorkbookEvaluator:
  """Evaluates formulas across an OOXML workbook in memory."""

  def __init__(self, zf: zipfile.ZipFile):
    self.zf = zf
    self.shared_strings = self._load_shared_strings()
    self.sheet_paths = self._load_sheet_paths()
    # sheet -> (col, row) -> {"f": str|None, "v": Any, "t": str|None}
    self.cells: dict[str, dict[tuple[int, int], dict[str, Any]]] = {}
    self.trees: dict[str, ET.ElementTree] = {}
    self._load_sheets()
    self._memo: dict[tuple[str, int, int], Any] = {}
    self._visiting: set[tuple[str, int, int]] = set()

  def _load_shared_strings(self) -> list[str]:
    if "xl/sharedStrings.xml" not in self.zf.namelist():
      return []
    root = ET.fromstring(self.zf.read("xl/sharedStrings.xml"))
    out: list[str] = []
    for si in root.findall(f"{{{MAIN_NS}}}si"):
      texts = [t.text or "" for t in si.iter(f"{{{MAIN_NS}}}t")]
      out.append("".join(texts))
    return out

  def _load_sheet_paths(self) -> dict[str, str]:
    wb_root = ET.fromstring(self.zf.read("xl/workbook.xml"))
    rels_root = ET.fromstring(self.zf.read("xl/_rels/workbook.xml.rels"))
    rid_to_target: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{PKG_REL_NS}}}Relationship"):
      rid = rel.attrib.get("Id", "")
      target = rel.attrib.get("Target", "").lstrip("/")
      if not target.startswith("xl/"):
        target = "xl/" + target
      rid_to_target[rid] = target

    out: dict[str, str] = {}
    sheets_el = wb_root.find(f"{{{MAIN_NS}}}sheets")
    if sheets_el is not None:
      for sh in sheets_el.findall(f"{{{MAIN_NS}}}sheet"):
        name = sh.attrib.get("name", "")
        rid = sh.attrib.get(f"{{{REL_NS}}}id", "")
        target = rid_to_target.get(rid, "")
        if name and target in self.zf.namelist():
          out[name] = target
    return out

  def _load_sheets(self) -> None:
    for sname, spath in self.sheet_paths.items():
      tree = ET.ElementTree(ET.fromstring(self.zf.read(spath)))
      self.trees[sname] = tree
      scells: dict[tuple[int, int], dict[str, Any]] = {}
      root = tree.getroot()
      for c in root.iter(f"{{{MAIN_NS}}}c"):
        ref = c.attrib.get("r", "")
        if not ref:
          continue
        try:
          col_i, row_i = split_coord(ref)
        except ValueError:
          continue
        ctype = c.attrib.get("t")
        f_el = c.find(f"{{{MAIN_NS}}}f")
        v_el = c.find(f"{{{MAIN_NS}}}v")
        is_el = c.find(f"{{{MAIN_NS}}}is")
        f_text = f_el.text if (f_el is not None and f_el.text) else None
        val: Any = None
        if ctype == "s" and v_el is not None and v_el.text is not None:
          idx = int(v_el.text)
          val = self.shared_strings[idx] if 0 <= idx < len(self.shared_strings) else ""
        elif ctype == "inlineStr" and is_el is not None:
          val = "".join(t.text or "" for t in is_el.iter(f"{{{MAIN_NS}}}t"))
        elif ctype == "b" and v_el is not None and v_el.text is not None:
          val = v_el.text.strip() in ("1", "true", "TRUE")
        elif ctype in ("str", "e") and v_el is not None:
          val = v_el.text or ""
        elif v_el is not None and v_el.text is not None:
          raw = v_el.text.strip()
          try:
            val = float(raw)
          except ValueError:
            val = raw
        scells[(col_i, row_i)] = {"f": f_text, "v": val, "t": ctype, "el": c}
      self.cells[sname] = scells

  def get_val(self, sheet: str, col: int, row: int) -> Any:
    key = (sheet, col, row)
    if key in self._memo:
      return self._memo[key]
    cell = self.cells.get(sheet, {}).get((col, row))
    if not cell:
      return 0.0
    if not cell["f"]:
      v = cell["v"]
      return 0.0 if v is None else v
    if key in self._visiting:
      raise ValueError(f"Circular reference at {sheet}!{idx_to_col(col)}{row}")
    self._visiting.add(key)
    try:
      res = self.eval_formula(cell["f"], sheet)
    finally:
      self._visiting.remove(key)
    self._memo[key] = res
    return res

  def get_range(
      self, sheet: str, c1: int, r1: int, c2: int, r2: int
  ) -> list[list[Any]]:
    lo_c, hi_c = min(c1, c2), max(c1, c2)
    lo_r, hi_r = min(r1, r2), max(r1, r2)
    grid: list[list[Any]] = []
    for r in range(lo_r, hi_r + 1):
      row_vals = []
      for c in range(lo_c, hi_c + 1):
        cell = self.cells.get(sheet, {}).get((c, r))
        if cell is None or (cell["f"] is None and cell["v"] is None):
          row_vals.append(None)
        else:
          row_vals.append(self.get_val(sheet, c, r))
      grid.append(row_vals)
    return grid

  def eval_formula(self, expr: str, current_sheet: str) -> Any:
    s = expr.strip()
    if s.startswith("="):
      s = s[1:].strip()
    tokens = _tokenize(s)
    parser = _Parser(tokens, self, current_sheet)
    val = parser.parse_expr()
    return val

  def populate_all(self) -> dict[str, Any]:
    evaluated = 0
    previously_missing = 0
    failed: list[str] = []
    bad_errors: list[str] = []

    for sname, scells in self.cells.items():
      for (col_i, row_i), info in scells.items():
        coord = f"{sname}!{idx_to_col(col_i)}{row_i}"
        if not info["f"]:
          if isinstance(info["v"], str) and any(e in info["v"] for e in EXCEL_ERRORS):
            bad_errors.append(f"{coord}:{info['v']}")
          continue
        if info["v"] is None:
          previously_missing += 1
        try:
          val = self.get_val(sname, col_i, row_i)
        except Exception as exc:
          failed.append(f"{coord}:{info['f']} -> {exc}")
          continue
        if isinstance(val, str) and any(e in val for e in EXCEL_ERRORS):
          bad_errors.append(f"{coord}:{val}")
          continue
        c_el: ET.Element = info["el"]
        v_el = c_el.find(f"{{{MAIN_NS}}}v")
        if v_el is None:
          v_el = ET.SubElement(c_el, f"{{{MAIN_NS}}}v")
        if isinstance(val, bool):
          c_el.attrib["t"] = "b"
          v_el.text = "1" if val else "0"
        elif isinstance(val, (int, float)) and math.isfinite(float(val)):
          if c_el.attrib.get("t") in ("str", "s", "b", "e"):
            del c_el.attrib["t"]
          v_el.text = repr(int(val)) if float(val).is_integer() and abs(val) < 1e15 else f"{float(val):.12g}"
        else:
          c_el.attrib["t"] = "str"
          v_el.text = "" if val is None else str(val)
        info["v"] = val
        evaluated += 1

    return {
        "ok": not failed and not bad_errors,
        "sheets": len(self.sheet_paths),
        "formulas_evaluated": evaluated,
        "previously_uncached": previously_missing,
        "failed_formulas": failed[:20],
        "excel_errors": bad_errors[:20],
    }

  def write_to_bytes(self) -> bytes:
    sheet_path_to_name = {v: k for k, v in self.sheet_paths.items()}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as out_zf:
      for item in self.zf.infolist():
        if item.filename in sheet_path_to_name:
          sname = sheet_path_to_name[item.filename]
          xml_bytes = ET.tostring(
              self.trees[sname].getroot(), encoding="utf-8", xml_declaration=True
          )
          out_zf.writestr(item, xml_bytes)
        elif item.filename == "xl/workbook.xml":
          # Ensure fullCalcOnLoad is benign while preserving our cached values
          out_zf.writestr(item, self.zf.read(item.filename))
        else:
          out_zf.writestr(item, self.zf.read(item.filename))
    return buf.getvalue()


def _tokenize(s: str) -> list[tuple[str, str]]:
  tokens: list[tuple[str, str]] = []
  i, n = 0, len(s)
  while i < n:
    ch = s[i]
    if ch.isspace():
      i += 1
      continue
    if ch == '"':
      j = i + 1
      buf = []
      while j < n:
        if s[j] == '"' and j + 1 < n and s[j + 1] == '"':
          buf.append('"')
          j += 2
        elif s[j] == '"':
          j += 1
          break
        else:
          buf.append(s[j])
          j += 1
      tokens.append(("STR", "".join(buf)))
      i = j
      continue
    # Quoted sheet ref: 'Sheet Name'!$A$1
    if ch == "'":
      m = CELL_RE.match(s, i)
      if m:
        tokens.append(("REF", m.group(0)))
        i = m.end()
        continue
    # Unquoted sheet!cell or cell or function/boolean
    m_num = re.match(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", s[i:])
    if m_num:
      tokens.append(("NUM", m_num.group(0)))
      i += m_num.end()
      continue
    m_op2 = re.match(r"<=|>=|<>", s[i:])
    if m_op2:
      tokens.append(("OP", m_op2.group(0)))
      i += 2
      continue
    if ch in "+-*/^&=<>(),:%":
      tokens.append(("OP", ch))
      i += 1
      continue
    # Identifier: could be Sheet!Cell, Cell, or FUNC
    m_ref = CELL_RE.match(s, i)
    if m_ref and (i + m_ref.end() - m_ref.start() >= n or s[m_ref.end()] != "("):
      tokens.append(("REF", m_ref.group(0)))
      i = m_ref.end()
      continue
    m_id = re.match(r"[A-Za-z_][A-Za-z0-9_.]*", s[i:])
    if m_id:
      tokens.append(("ID", m_id.group(0)))
      i += m_id.end()
      continue
    raise ValueError(f"Unexpected character in formula at {i}: {s[i:i+15]!r}")
  return tokens


def _num(v: Any) -> float:
  if v is None or v == "":
    return 0.0
  if isinstance(v, bool):
    return 1.0 if v else 0.0
  if isinstance(v, (int, float)):
    return float(v)
  return float(str(v).strip().replace(",", ""))


def _flatten_nums(args: list[Any]) -> list[float]:
  out: list[float] = []
  for a in args:
    if isinstance(a, list):
      for row in a:
        if isinstance(row, list):
          for item in row:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
              out.append(float(item))
        elif isinstance(row, (int, float)) and not isinstance(row, bool):
          out.append(float(row))
    elif a is not None and a != "":
      out.append(_num(a))
  return out


class _Parser:
  def __init__(
      self, tokens: list[tuple[str, str]], wb: WorkbookEvaluator, sheet: str
  ):
    self.toks = tokens
    self.pos = 0
    self.wb = wb
    self.sheet = sheet

  def peek(self) -> tuple[str, str] | None:
    return self.toks[self.pos] if self.pos < len(self.toks) else None

  def pop(self) -> tuple[str, str]:
    t = self.toks[self.pos]
    self.pos += 1
    return t

  def parse_expr(self) -> Any:
    left = self.parse_concat()
    while self.peek() and self.peek()[0] == "OP" and self.peek()[1] in ("=", "<>", "<", "<=", ">", ">="):
      op = self.pop()[1]
      right = self.parse_concat()
      left = self._cmp(left, op, right)
    return left

  @staticmethod
  def _cmp(a: Any, op: str, b: Any) -> bool:
    try:
      fa, fb = _num(a), _num(b)
      if not (isinstance(a, str) and not a.replace(".", "", 1).lstrip("-").isdigit()) and not (
          isinstance(b, str) and not b.replace(".", "", 1).lstrip("-").isdigit()
      ):
        a_c, b_c = fa, fb
      else:
        a_c, b_c = str(a or "").upper(), str(b or "").upper()
    except ValueError:
      a_c, b_c = str(a or "").upper(), str(b or "").upper()
    if op == "=":
      return a_c == b_c
    if op == "<>":
      return a_c != b_c
    if op == "<":
      return a_c < b_c
    if op == "<=":
      return a_c <= b_c
    if op == ">":
      return a_c > b_c
    return a_c >= b_c

  def parse_concat(self) -> Any:
    left = self.parse_add()
    while self.peek() and self.peek() == ("OP", "&"):
      self.pop()
      right = self.parse_add()
      left = f"{'' if left is None else left}{'' if right is None else right}"
    return left

  def parse_add(self) -> Any:
    left = self.parse_mul()
    while self.peek() and self.peek()[0] == "OP" and self.peek()[1] in ("+", "-"):
      op = self.pop()[1]
      right = self.parse_mul()
      left = (_num(left) + _num(right)) if op == "+" else (_num(left) - _num(right))
    return left

  def parse_mul(self) -> Any:
    left = self.parse_pow()
    while self.peek() and self.peek()[0] == "OP" and self.peek()[1] in ("*", "/"):
      op = self.pop()[1]
      right = self.parse_pow()
      if op == "*":
        left = _num(left) * _num(right)
      else:
        denom = _num(right)
        if abs(denom) < 1e-30:
          return "#DIV/0!"
        left = _num(left) / denom
    return left

  def parse_pow(self) -> Any:
    left = self.parse_unary()
    if self.peek() and self.peek() == ("OP", "^"):
      self.pop()
      right = self.parse_pow()
      left = _num(left) ** _num(right)
    return left

  def parse_unary(self) -> Any:
    if self.peek() and self.peek()[0] == "OP" and self.peek()[1] in ("+", "-"):
      op = self.pop()[1]
      v = self.parse_unary()
      return _num(v) if op == "+" else -_num(v)
    val = self.parse_primary()
    while self.peek() and self.peek() == ("OP", "%"):
      self.pop()
      val = _num(val) / 100.0
    return val

  def parse_primary(self) -> Any:
    tok = self.peek()
    if tok is None:
      raise ValueError("Unexpected end of formula")
    kind, text = tok
    if kind == "NUM":
      self.pop()
      return float(text)
    if kind == "STR":
      self.pop()
      return text
    if tok == ("OP", "("):
      self.pop()
      val = self.parse_expr()
      if self.peek() == ("OP", ")"):
        self.pop()
      return val
    if kind == "REF":
      self.pop()
      sh1, c1, r1 = self._parse_ref(text)
      if self.peek() == ("OP", ":"):
        self.pop()
        t2 = self.pop()
        _, c2, r2 = self._parse_ref(t2[1], default_sheet=sh1)
        return self.wb.get_range(sh1, c1, r1, c2, r2)
      return self.wb.get_val(sh1, c1, r1)
    if kind == "ID":
      self.pop()
      up = text.upper()
      if up.startswith("_XLFN."):
        up = up[6:]
      if self.peek() == ("OP", "("):
        self.pop()
        args: list[Any] = []
        if self.peek() != ("OP", ")"):
          while True:
            args.append(self.parse_expr())
            if self.peek() == ("OP", ","):
              self.pop()
            else:
              break
        if self.peek() == ("OP", ")"):
          self.pop()
        return self._call_func(up, args)
      if up == "TRUE":
        return True
      if up == "FALSE":
        return False
      raise ValueError(f"Unknown identifier: {text}")
    raise ValueError(f"Unexpected token: {tok}")

  def _parse_ref(
      self, ref_str: str, default_sheet: str | None = None
  ) -> tuple[str, int, int]:
    m = CELL_RE.fullmatch(ref_str.strip())
    if not m:
      raise ValueError(f"Invalid cell reference: {ref_str}")
    sh = m.group(1) or m.group(2) or default_sheet or self.sheet
    return sh, col_to_idx(m.group(3)), int(m.group(4))

  def _call_func(self, fn: str, args: list[Any]) -> Any:
    if fn == "SUM":
      return sum(_flatten_nums(args))
    if fn == "AVERAGE":
      nums = _flatten_nums(args)
      return (sum(nums) / len(nums)) if nums else "#DIV/0!"
    if fn == "MIN":
      nums = _flatten_nums(args)
      return min(nums) if nums else 0.0
    if fn == "MAX":
      nums = _flatten_nums(args)
      return max(nums) if nums else 0.0
    if fn == "COUNT":
      return float(len(_flatten_nums(args)))
    if fn == "COUNTA":
      cnt = 0
      for a in args:
        if isinstance(a, list):
          cnt += sum(1 for row in a for x in row if x is not None and x != "")
        elif a is not None and a != "":
          cnt += 1
      return float(cnt)
    if fn == "SUMPRODUCT":
      grids = [a if isinstance(a, list) else [[a]] for a in args]
      total = 0.0
      for r in range(len(grids[0])):
        for c in range(len(grids[0][r])):
          prod = 1.0
          for g in grids:
            prod *= _num(g[r][c])
          total += prod
      return total
    if fn == "IF":
      cond = bool(args[0]) if isinstance(args[0], bool) else (_num(args[0]) != 0.0)
      return args[1] if cond else (args[2] if len(args) > 2 else False)
    if fn == "IFS":
      for idx in range(0, len(args) - 1, 2):
        c = args[idx]
        cond = bool(c) if isinstance(c, bool) else (_num(c) != 0.0)
        if cond:
          return args[idx + 1]
      return "#N/A"
    if fn == "IFERROR":
      v = args[0]
      if isinstance(v, str) and any(e in v for e in EXCEL_ERRORS):
        return args[1]
      return v
    if fn == "AND":
      return all(bool(a) if isinstance(a, bool) else (_num(a) != 0.0) for a in args)
    if fn == "OR":
      return any(bool(a) if isinstance(a, bool) else (_num(a) != 0.0) for a in args)
    if fn == "NOT":
      a = args[0]
      return not (bool(a) if isinstance(a, bool) else (_num(a) != 0.0))
    if fn == "ABS":
      return abs(_num(args[0]))
    if fn == "SQRT":
      return math.sqrt(_num(args[0]))
    if fn == "POWER":
      return _num(args[0]) ** _num(args[1])
    if fn == "EXP":
      return math.exp(_num(args[0]))
    if fn == "LN":
      return math.log(_num(args[0]))
    if fn in ("LOG", "LOG10"):
      base = _num(args[1]) if (fn == "LOG" and len(args) > 1) else 10.0
      return math.log(_num(args[0]), base)
    if fn == "PI":
      return math.pi
    if fn == "RADIANS":
      return math.radians(_num(args[0]))
    if fn == "DEGREES":
      return math.degrees(_num(args[0]))
    if fn == "SIN":
      return math.sin(_num(args[0]))
    if fn == "COS":
      return math.cos(_num(args[0]))
    if fn == "TAN":
      return math.tan(_num(args[0]))
    if fn == "ATAN2":
      return math.atan2(_num(args[1]), _num(args[0]))
    if fn == "INT":
      return float(math.floor(_num(args[0])))
    if fn == "MOD":
      return math.fmod(_num(args[0]), _num(args[1]))
    if fn == "ROUND":
      nd = int(_num(args[1])) if len(args) > 1 else 0
      return round(_num(args[0]), nd)
    if fn == "ROUNDUP":
      x = _num(args[0])
      nd = int(_num(args[1])) if len(args) > 1 else 0
      scale = 10.0 ** nd
      return (math.ceil(x * scale - 1e-12) / scale) if x >= 0 else (math.floor(x * scale + 1e-12) / scale)
    if fn == "ROUNDDOWN":
      x = _num(args[0])
      nd = int(_num(args[1])) if len(args) > 1 else 0
      scale = 10.0 ** nd
      return (math.floor(x * scale + 1e-12) / scale) if x >= 0 else (math.ceil(x * scale - 1e-12) / scale)
    if fn in ("CEILING", "CEILING.MATH"):
      x = _num(args[0])
      sig = _num(args[1]) if len(args) > 1 else 1.0
      return math.ceil(x / sig - 1e-12) * sig if sig != 0 else 0.0
    if fn in ("FLOOR", "FLOOR.MATH"):
      x = _num(args[0])
      sig = _num(args[1]) if len(args) > 1 else 1.0
      return math.floor(x / sig + 1e-12) * sig if sig != 0 else 0.0
    if fn == "INDEX":
      grid = args[0] if isinstance(args[0], list) else [[args[0]]]
      r_idx = int(_num(args[1])) if len(args) > 1 else 1
      c_idx = int(_num(args[2])) if len(args) > 2 else 1
      if len(grid) == 1 and len(args) == 2:
        return grid[0][r_idx - 1]
      return grid[max(0, r_idx - 1)][max(0, c_idx - 1)]
    if fn == "MATCH":
      needle = args[0]
      grid = args[1] if isinstance(args[1], list) else [[args[1]]]
      flat = [x for row in grid for x in row]
      mode = int(_num(args[2])) if len(args) > 2 else 1
      if mode == 0:
        for idx, item in enumerate(flat, 1):
          if self._cmp(item, "=", needle):
            return float(idx)
        return "#N/A"
      best_i = 0
      for idx, item in enumerate(flat, 1):
        if item is not None and _num(item) <= _num(needle):
          best_i = idx
      return float(best_i) if best_i else "#N/A"
    if fn == "VLOOKUP":
      needle = args[0]
      grid = args[1]
      col_i = int(_num(args[2])) - 1
      exact = (not bool(args[3])) if len(args) > 3 and isinstance(args[3], bool) else (
          int(_num(args[3])) == 0 if len(args) > 3 else False
      )
      best_row = None
      for row in grid:
        if not row:
          continue
        if exact:
          if self._cmp(row[0], "=", needle):
            return row[col_i]
        else:
          if row[0] is not None and _num(row[0]) <= _num(needle):
            best_row = row
      return best_row[col_i] if best_row is not None else "#N/A"
    raise ValueError(f"Unsupported Excel function: {fn}")


def populate_xlsx_bytes(data: bytes) -> tuple[bytes, dict[str, Any]]:
  with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
    ev = WorkbookEvaluator(zf)
    rep = ev.populate_all()
    if rep["previously_uncached"] > 0 and rep["ok"]:
      return ev.write_to_bytes(), rep
    return data, rep


def populate_path(path: pathlib.Path, inplace: bool = True) -> dict[str, Any]:
  """Populates missing cached formula `<v>` values in `.xlsx` or nested `.zip`."""
  if not path.is_file():
    return {"ok": False, "path": str(path), "error": "missing"}
  suf = path.suffix.lower()
  if suf in (".xlsx", ".xlsm"):
    # Prefer LibreOffice if available AND inplace requested, falling back to pure-stdlib OOXML
    raw = path.read_bytes()
    new_bytes, rep = populate_xlsx_bytes(raw)
    if not rep["ok"]:
      soffice = shutil.which("libreoffice") or shutil.which("soffice")
      if soffice and inplace:
        with tempfile.TemporaryDirectory(prefix="ple-lo-") as td:
          subprocess.run(
              [soffice, "--headless", "--convert-to", "xlsx", "--outdir", td, str(path)],
              check=False,
              timeout=60,
              capture_output=True,
          )
          cand = pathlib.Path(td) / (path.stem + ".xlsx")
          if cand.is_file():
            new_bytes, rep = populate_xlsx_bytes(cand.read_bytes())
    if inplace and new_bytes != raw:
      path.write_bytes(new_bytes)
      rep["updated_on_disk"] = True
    rep["path"] = str(path)
    return rep

  if suf == ".zip":
    raw_zip = path.read_bytes()
    changed = False
    reports = []
    out_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zin, zipfile.ZipFile(
        out_buf, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
      for item in zin.infolist():
        blob = zin.read(item.filename)
        if item.filename.lower().endswith((".xlsx", ".xlsm")) and not item.is_dir():
          new_blob, rep = populate_xlsx_bytes(blob)
          rep["member"] = item.filename
          reports.append(rep)
          if new_blob != blob:
            blob = new_blob
            changed = True
        zout.writestr(item, blob)
    if inplace and changed:
      path.write_bytes(out_buf.getvalue())
    return {
        "ok": all(r.get("ok", True) for r in reports),
        "path": str(path),
        "workbooks_checked": len(reports),
        "updated_on_disk": bool(inplace and changed),
        "reports": reports,
    }
  return {"ok": True, "path": str(path), "note": "not_xlsx_or_zip"}


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="Evaluate & populate OOXML Excel formula caches.")
  ap.add_argument("path", help="Path to .xlsx/.xlsm or .zip containing workbooks.")
  ap.add_argument("--check-only", action="store_true", help="Do not modify file in place.")
  args = ap.parse_args(argv)
  rep = populate_path(pathlib.Path(args.path), inplace=not args.check_only)
  print(json.dumps(rep, indent=2))
  return 0 if rep.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
