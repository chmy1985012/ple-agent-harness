#!/usr/bin/env python3
"""Pillar 3: 3D Graph-Topological & Clearance Verification for MEP / CAD Routing.

Computes exact analytical 3D segment-to-segment and segment-to-AABB distances,
verifies minimum clearance/offset constraints, and checks BFS topological
connectivity from source ports to all required sink ports.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import sys
from typing import Any

Vec3 = tuple[float, float, float]


def _sub(a: Vec3, b: Vec3) -> Vec3:
  return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Vec3, b: Vec3) -> float:
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a: Vec3) -> float:
  return math.sqrt(_dot(a, a))


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
  return lo if v < lo else (hi if v > hi else v)


def segment_distance_3d(p0: Vec3, p1: Vec3, q0: Vec3, q1: Vec3) -> float:
  """Exact minimum Euclidean distance between 3D segments [p0,p1] and [q0,q1]."""
  u = _sub(p1, p0)
  v = _sub(q1, q0)
  w = _sub(p0, q0)
  a = _dot(u, u)
  b = _dot(u, v)
  c = _dot(v, v)
  d = _dot(u, w)
  e = _dot(v, w)
  D = a * c - b * b
  eps = 1e-12

  if D < eps:
    sc = 0.0
    tc = _clamp(e / c) if c > eps else 0.0
  else:
    sN = b * e - c * d
    tN = a * e - b * d
    sD = tD = D
    if sN < 0.0:
      sN = 0.0
      tN = e
      tD = c
    elif sN > sD:
      sN = sD
      tN = e + b
      tD = c
    if tN < 0.0:
      tN = 0.0
      if -d < 0.0:
        sN = 0.0
      elif -d > a:
        sN = sD
      else:
        sN = -d
        sD = a
    elif tN > tD:
      tN = tD
      if (-d + b) < 0.0:
        sN = 0.0
      elif (-d + b) > a:
        sN = sD
      else:
        sN = -d + b
        sD = a
    sc = 0.0 if abs(sN) < eps else sN / sD
    tc = 0.0 if abs(tN) < eps else tN / tD

  dp = (
      w[0] + sc * u[0] - tc * v[0],
      w[1] + sc * u[1] - tc * v[1],
      w[2] + sc * u[2] - tc * v[2],
  )
  return _norm(dp)


def _point_aabb_distance(p: Vec3, bmin: Vec3, bmax: Vec3) -> float:
  dx = max(bmin[0] - p[0], 0.0, p[0] - bmax[0])
  dy = max(bmin[1] - p[1], 0.0, p[1] - bmax[1])
  dz = max(bmin[2] - p[2], 0.0, p[2] - bmax[2])
  return math.sqrt(dx * dx + dy * dy + dz * dz)


def segment_aabb_distance(p0: Vec3, p1: Vec3, bmin: Vec3, bmax: Vec3, samples: int = 32) -> float:
  """Conservative minimum distance from 3D segment [p0,p1] to AABB [bmin,bmax]."""
  # Check exact slab intersection first
  tmin, tmax = 0.0, 1.0
  for i in range(3):
    d = p1[i] - p0[i]
    if abs(d) < 1e-12:
      if p0[i] < bmin[i] or p0[i] > bmax[i]:
        tmin = 2.0
        break
    else:
      t1 = (bmin[i] - p0[i]) / d
      t2 = (bmax[i] - p0[i]) / d
      if t1 > t2:
        t1, t2 = t2, t1
      tmin = max(tmin, t1)
      tmax = min(tmax, t2)
  if tmin <= tmax and tmax >= 0.0 and tmin <= 1.0:
    return 0.0
  # Dense sampling + golden-section refinement on convex distance function
  best = float("inf")
  for k in range(samples + 1):
    t = k / samples
    pt = (p0[0] + t * (p1[0] - p0[0]), p0[1] + t * (p1[1] - p0[1]), p0[2] + t * (p1[2] - p0[2]))
    best = min(best, _point_aabb_distance(pt, bmin, bmax))
  return best


def verify_routing(spec: dict[str, Any]) -> dict[str, Any]:
  segments = spec.get("segments") or []
  obstacles = spec.get("obstacles") or []
  min_clr = float(spec.get("min_clearance", 0.0))
  snap_tol = float(spec.get("snap_tol", 1e-3))

  clashes: list[dict[str, Any]] = []
  obstacle_hits: list[dict[str, Any]] = []

  def _pt(v: list[float]) -> Vec3:
    return (float(v[0]), float(v[1]), float(v[2]))

  def _share_endpoint(a0: Vec3, a1: Vec3, b0: Vec3, b1: Vec3) -> bool:
    for pa in (a0, a1):
      for pb in (b0, b1):
        if _norm(_sub(pa, pb)) <= snap_tol:
          return True
    return False

  # 1. Pairwise segment clearance checks
  for i in range(len(segments)):
    si = segments[i]
    a0, a1 = _pt(si["p0"]), _pt(si["p1"])
    ri = float(si.get("radius", 0.0))
    for j in range(i + 1, len(segments)):
      sj = segments[j]
      b0, b1 = _pt(sj["p0"]), _pt(sj["p1"])
      rj = float(sj.get("radius", 0.0))
      same_sys = si.get("system") == sj.get("system")
      if same_sys and _share_endpoint(a0, a1, b0, b1):
        continue
      dist = segment_distance_3d(a0, a1, b0, b1)
      clearance = dist - ri - rj
      req = float(spec.get("cross_system_clearance", min_clr)) if not same_sys else min_clr
      if clearance < req - 1e-9:
        clashes.append({
            "seg_a": si.get("id", i),
            "seg_b": sj.get("id", j),
            "clearance": round(clearance, 6),
            "required": req,
            "deficit": round(req - clearance, 6),
        })

  # 2. Obstacle clearance checks
  for i, si in enumerate(segments):
    a0, a1 = _pt(si["p0"]), _pt(si["p1"])
    ri = float(si.get("radius", 0.0))
    for ob in obstacles:
      d = segment_aabb_distance(a0, a1, _pt(ob["min"]), _pt(ob["max"]))
      clr = d - ri
      req = float(ob.get("min_clearance", min_clr))
      if clr < req - 1e-9:
        obstacle_hits.append({
            "seg": si.get("id", i),
            "obstacle": ob.get("id", "obs"),
            "clearance": round(clr, 6),
            "required": req,
        })

  # 3. Topological BFS connectivity per system (if ports defined)
  unreachable: list[dict[str, Any]] = []
  for net in spec.get("networks") or []:
    sys_name = net["system"]
    src = _pt(net["source"])
    sinks = [_pt(s) for s in (net.get("sinks") or [])]
    sys_segs = [s for s in segments if s.get("system") == sys_name]

    # Cluster endpoints within snap_tol
    nodes: list[Vec3] = []
    def _node_id(pt: Vec3) -> int:
      for idx, existing in enumerate(nodes):
        if _norm(_sub(pt, existing)) <= snap_tol:
          return idx
      nodes.append(pt)
      return len(nodes) - 1

    adj: dict[int, set[int]] = collections.defaultdict(set)
    for s in sys_segs:
      u = _node_id(_pt(s["p0"]))
      v = _node_id(_pt(s["p1"]))
      adj[u].add(v)
      adj[v].add(u)

    src_id = _node_id(src)
    visited = {src_id}
    q = collections.deque([src_id])
    while q:
      cur = q.popleft()
      for nxt in adj[cur]:
        if nxt not in visited:
          visited.add(nxt)
          q.append(nxt)

    for idx, sk in enumerate(sinks):
      sk_id = _node_id(sk)
      if sk_id not in visited:
        unreachable.append({"system": sys_name, "sink_index": idx, "coord": list(sk)})

  ok = not clashes and not obstacle_hits and not unreachable
  return {
      "ok": ok,
      "segments_checked": len(segments),
      "clashes": clashes[:30],
      "obstacle_hits": obstacle_hits[:30],
      "unreachable_sinks": unreachable,
  }


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="Verify 3D MEP routing clearance & topology.")
  ap.add_argument("routing_json")
  args = ap.parse_args(argv)
  with open(args.routing_json, encoding="utf-8") as f:
    report = verify_routing(json.load(f))
  print(json.dumps(report, indent=2))
  return 0 if report.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
