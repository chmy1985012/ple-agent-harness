#!/usr/bin/env python3
"""Pillar 2: Physical Invariance, Unit Consistency & Dual-Method Cross-Check.

Pure-stdlib engineering verification helper for:
  1. Exact SI <-> US Customary unit conversions (zero silent unit drift).
  2. Dual-method analytical vs numerical cross-checking (rel_err <= 1e-4 gate).
  3. Static equilibrium (sum F = 0, sum M = 0) & flow/energy conservation checks.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Any

# Linear conversion factors to canonical SI base per dimension: (dimension, factor_to_si)
UNITS: dict[str, tuple[str, float]] = {
    # Length -> m
    "m": ("length", 1.0),
    "mm": ("length", 1e-3),
    "cm": ("length", 1e-2),
    "km": ("length", 1e3),
    "in": ("length", 0.0254),
    "ft": ("length", 0.3048),
    # Area -> m^2
    "m2": ("area", 1.0),
    "mm2": ("area", 1e-6),
    "in2": ("area", 0.0254 ** 2),
    "ft2": ("area", 0.3048 ** 2),
    # Force -> N
    "N": ("force", 1.0),
    "kN": ("force", 1e3),
    "MN": ("force", 1e6),
    "lbf": ("force", 4.4482216152605),
    "kip": ("force", 4448.2216152605),
    # Pressure / Stress -> Pa
    "Pa": ("pressure", 1.0),
    "kPa": ("pressure", 1e3),
    "MPa": ("pressure", 1e6),
    "psi": ("pressure", 6894.757293168),
    "ksi": ("pressure", 6894757.293168),
    "psf": ("pressure", 47.88025898033584),
    "ksf": ("pressure", 47880.25898033584),
    # Moment -> N*m
    "N_m": ("moment", 1.0),
    "kN_m": ("moment", 1e3),
    "ft_lb": ("moment", 1.3558179483314004),
    "kip_ft": ("moment", 1355.8179483314004),
    # Power -> W
    "W": ("power", 1.0),
    "kW": ("power", 1e3),
    "MW": ("power", 1e6),
    "BTU_hr": ("power", 0.2930710701722222),
    "ton_ref": ("power", 3516.852842066667),
    # Volumetric Flow -> m^3/s
    "m3_s": ("flow", 1.0),
    "L_s": ("flow", 1e-3),
    "CFM": ("flow", 0.0004719474432),
    "gpm": ("flow", 6.30901964e-5),
}


def convert_unit(value: float, src: str, dst: str) -> float:
  if src in ("C", "F", "K") or dst in ("C", "F", "K"):
    if src == "C":
      k = value + 273.15
    elif src == "F":
      k = (value - 32.0) * 5.0 / 9.0 + 273.15
    elif src == "K":
      k = value
    else:
      raise ValueError(f"Incompatible temperature conversion: {src} -> {dst}")
    if dst == "K":
      return k
    if dst == "C":
      return k - 273.15
    if dst == "F":
      return (k - 273.15) * 9.0 / 5.0 + 32.0
    raise ValueError(f"Incompatible temperature conversion: {src} -> {dst}")
  if src not in UNITS or dst not in UNITS:
    raise ValueError(f"Unknown unit(s): {src} -> {dst}")
  d1, f1 = UNITS[src]
  d2, f2 = UNITS[dst]
  if d1 != d2:
    raise ValueError(f"Dimensional mismatch: {src} ({d1}) vs {dst} ({d2})")
  return value * f1 / f2


def cross_check(
    analytical: float, numerical: float, rtol: float = 1e-4, atol: float = 1e-9
) -> dict[str, Any]:
  diff = abs(analytical - numerical)
  denom = max(abs(analytical), abs(numerical), 1e-15)
  rel_err = diff / denom
  passed = diff <= max(atol, rtol * denom)
  return {
      "ok": passed,
      "analytical": analytical,
      "numerical": numerical,
      "abs_err": diff,
      "rel_err": rel_err,
      "rtol": rtol,
  }


def check_invariance(spec: dict[str, Any]) -> dict[str, Any]:
  """Checks static equilibrium and/or conservation balances."""
  checks = []
  tol = float(spec.get("tol", 1e-4))
  for eq in spec.get("balances") or []:
    name = eq.get("name", "balance")
    inflows = [float(x) for x in (eq.get("inflows") or [])]
    outflows = [float(x) for x in (eq.get("outflows") or [])]
    storage = float(eq.get("storage", 0.0))
    residual = sum(inflows) - sum(outflows) - storage
    scale = max(sum(abs(x) for x in inflows), sum(abs(x) for x in outflows), abs(storage), 1.0)
    rel = abs(residual) / scale
    checks.append({
        "name": name,
        "ok": rel <= tol,
        "residual": residual,
        "rel_residual": rel,
        "tol": tol,
    })
  for vec_check in spec.get("equilibrium") or []:
    name = vec_check.get("name", "equilibrium")
    vectors = vec_check.get("vectors") or []
    dim = len(vectors[0]) if vectors else 3
    sums = [sum(float(v[i]) for v in vectors) for i in range(dim)]
    norm = math.sqrt(sum(s * s for s in sums))
    scale = max(
        sum(math.sqrt(sum(float(c) ** 2 for c in v)) for v in vectors),
        1.0,
    )
    rel = norm / scale
    checks.append({
        "name": name,
        "ok": rel <= tol,
        "net_vector": sums,
        "rel_residual": rel,
        "tol": tol,
    })
  return {
      "ok": bool(checks) and all(c["ok"] for c in checks),
      "checks": checks,
  }


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="Physical invariance & dual-method verifier.")
  sub = ap.add_subparsers(dest="cmd", required=True)

  p_conv = sub.add_parser("convert")
  p_conv.add_argument("value", type=float)
  p_conv.add_argument("src")
  p_conv.add_argument("dst")

  p_cc = sub.add_parser("cross_check")
  p_cc.add_argument("analytical", type=float)
  p_cc.add_argument("numerical", type=float)
  p_cc.add_argument("--rtol", type=float, default=1e-4)

  p_inv = sub.add_parser("invariance")
  p_inv.add_argument("spec_json")

  args = ap.parse_args(argv)
  if args.cmd == "convert":
    res = {"ok": True, "value": convert_unit(args.value, args.src, args.dst), "unit": args.dst}
  elif args.cmd == "cross_check":
    res = cross_check(args.analytical, args.numerical, rtol=args.rtol)
  else:
    with open(args.spec_json, encoding="utf-8") as f:
      res = check_invariance(json.load(f))
  print(json.dumps(res, indent=2))
  return 0 if res.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
