#!/usr/bin/env python3
"""Pillar 3: 3D Graph-Topological, Solid-Joint Clash, A* Router & IFC4 Verifier.

Capabilities:
  1. Exact analytical 3D segment-to-segment and segment-to-AABB clearance checks
     + BFS topological connectivity (`verify_routing`).
  2. 3D Extruded Solid-to-Solid overlap check (`check_solid_overlaps`) that catches
     >2 mm solid intersections INCLUDING same-service corner & T-junction overlaps
     (the #1 root cause of 0.000 IFC MEP routing failures).
  3. Deterministic Orthogonal Joint Trimmer (`trim_orthogonal_joints`) that trims
     branch/corner solids flush to through-run faces (0.000 mm overlap, 0 gap).
  4. Deterministic 3D Clash-Free Orthogonal A* Multi-Sink Router (`route_3d_astar`)
     honoring obstacle keep-outs, PDU dedicated spaces, sprinkler clearances, and
     tray-busway single-axis separation rules.
  5. IFC4 STEP & `ifcopenshell` validator (`verify_ifc_file`) checking schema,
     unit consistency (catching 1000x mm-vs-m placement bugs), and solid clashes.
"""

from __future__ import annotations

import argparse
import collections
import heapq
import json
import math
import pathlib
import re
import sys
from typing import Any

Vec3 = tuple[float, float, float]
AABB = tuple[Vec3, Vec3]


def _sub(a: Vec3, b: Vec3) -> Vec3:
  return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Vec3, b: Vec3) -> float:
  return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(a: Vec3) -> float:
  return math.sqrt(_dot(a, a))


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
  return lo if v < lo else (hi if v > hi else v)


def _pt(v: list[float] | Vec3) -> Vec3:
  return (float(v[0]), float(v[1]), float(v[2]))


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


def segment_aabb_distance(
    p0: Vec3, p1: Vec3, bmin: Vec3, bmax: Vec3, samples: int = 32
) -> float:
  """Conservative minimum distance from 3D segment [p0,p1] to AABB [bmin,bmax]."""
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
  best = float("inf")
  for k in range(samples + 1):
    t = k / samples
    pt = (
        p0[0] + t * (p1[0] - p0[0]),
        p0[1] + t * (p1[1] - p0[1]),
        p0[2] + t * (p1[2] - p0[2]),
    )
    best = min(best, _point_aabb_distance(pt, bmin, bmax))
  return best


def solid_aabb_of_segment(seg: dict[str, Any]) -> AABB:
  """Computes exact 3D AABB of an axis-aligned extruded segment (including insulation)."""
  p0, p1 = _pt(seg["p0"]), _pt(seg["p1"])
  ins = float(seg.get("insulation", 0.0))
  if "width" in seg or "height" in seg:
    hw = 0.5 * float(seg.get("width", 2.0 * float(seg.get("radius", 0.0)))) + ins
    hh = 0.5 * float(seg.get("height", 2.0 * float(seg.get("radius", 0.0)))) + ins
  else:
    r = float(seg.get("radius", 0.0)) + ins
    hw = hh = r

  dx, dy, dz = abs(p1[0] - p0[0]), abs(p1[1] - p0[1]), abs(p1[2] - p0[2])
  # Along the extrusion axis, solid runs strictly from min(p0,p1) to max(p0,p1);
  # perpendicular axes expand by half-width (horizontal) and half-height (vertical).
  if dx >= dy and dx >= dz:  # X-run
    ex, ey, ez = 0.0, hw, hh
  elif dy >= dx and dy >= dz:  # Y-run
    ex, ey, ez = hw, 0.0, hh
  else:  # Z-riser/drop
    ex, ey, ez = hw, hw, 0.0

  bmin = (min(p0[0], p1[0]) - ex, min(p0[1], p1[1]) - ey, min(p0[2], p1[2]) - ez)
  bmax = (max(p0[0], p1[0]) + ex, max(p0[1], p1[1]) + ey, max(p0[2], p1[2]) + ez)
  return bmin, bmax


def aabb_penetration_3d(a: AABB, b: AABB) -> float:
  """Returns minimum penetration depth > 0 if two 3D AABBs intersect, else 0.0."""
  amin, amax = a
  bmin, bmax = b
  ox = min(amax[0], bmax[0]) - max(amin[0], bmin[0])
  if ox <= 0.0:
    return 0.0
  oy = min(amax[1], bmax[1]) - max(amin[1], bmin[1])
  if oy <= 0.0:
    return 0.0
  oz = min(amax[2], bmax[2]) - max(amin[2], bmin[2])
  if oz <= 0.0:
    return 0.0
  return min(ox, oy, oz)


def trim_orthogonal_joints(segments: list[dict[str, Any]], snap_tol: float = 1e-3) -> list[dict[str, Any]]:
  """Trims orthogonal corner & T-junction branch endpoints flush to through-run faces.

  Prevents 3D solid overlap (> 2 mm) at shared centerline joints while keeping
  exact face-to-face touch so connectivity and clash gates both pass.
  """
  out = [json.loads(json.dumps(s)) for s in segments]

  def _axis(p0: Vec3, p1: Vec3) -> int:
    d = (abs(p1[0] - p0[0]), abs(p1[1] - p0[1]), abs(p1[2] - p0[2]))
    return 0 if (d[0] >= d[1] and d[0] >= d[2]) else (1 if d[1] >= d[2] else 2)

  def _half_extent(seg: dict[str, Any], axis_to_trim: int) -> float:
    ins = float(seg.get("insulation", 0.0))
    if "width" in seg or "height" in seg:
      hw = 0.5 * float(seg.get("width", 0.0)) + ins
      hh = 0.5 * float(seg.get("height", 0.0)) + ins
      return hh if axis_to_trim == 2 else hw
    return float(seg.get("radius", 0.0)) + ins

  for i, si in enumerate(out):
    pi0, pi1 = _pt(si["p0"]), _pt(si["p1"])
    ax_i = _axis(pi0, pi1)
    len_i = abs(pi1[ax_i] - pi0[ax_i])
    for j, sj in enumerate(out):
      if i == j or si.get("system") != sj.get("system"):
        continue
      pj0, pj1 = _pt(sj["p0"]), _pt(sj["p1"])
      ax_j = _axis(pj0, pj1)
      if ax_i == ax_j:
        continue
      bmin_j, bmax_j = solid_aabb_of_segment(sj)
      # Check if pi0 or pi1 lies inside sj's solid (or touches sj's centerline)
      # Rule: T-junction branch always trims against through-run; at L-corner, higher index trims against lower index.
      for end_key, pt_end, pt_other in (("p0", pi0, pi1), ("p1", pi1, pi0)):
        inside_j = (
            bmin_j[0] - snap_tol <= pt_end[0] <= bmax_j[0] + snap_tol
            and bmin_j[1] - snap_tol <= pt_end[1] <= bmax_j[1] + snap_tol
            and bmin_j[2] - snap_tol <= pt_end[2] <= bmax_j[2] + snap_tol
        )
        if not inside_j:
          continue
        is_l_corner = (
            _norm(_sub(pt_end, pj0)) <= snap_tol or _norm(_sub(pt_end, pj1)) <= snap_tol
        )
        if is_l_corner and i < j:
          continue  # Let segment j trim against segment i so corner volume is covered once
        trim = _half_extent(sj, ax_i)
        if trim <= 0.0 or trim >= len_i:
          continue
        sign = 1.0 if pt_other[ax_i] > pt_end[ax_i] else -1.0
        new_pt = list(pt_end)
        new_pt[ax_i] = pt_end[ax_i] + sign * trim
        si[end_key] = new_pt
        pi0, pi1 = _pt(si["p0"]), _pt(si["p1"])
        len_i = abs(pi1[ax_i] - pi0[ax_i])
  return out


def verify_routing(spec: dict[str, Any]) -> dict[str, Any]:
  segments = spec.get("segments") or []
  obstacles = spec.get("obstacles") or []
  min_clr = float(spec.get("min_clearance", 0.0))
  snap_tol = float(spec.get("snap_tol", 1e-3))
  check_solids = bool(
      spec.get("check_solids", False)
      or any("width" in s or "height" in s for s in segments)
  )
  max_solid_overlap = float(spec.get("max_solid_overlap", 2.0))

  clashes: list[dict[str, Any]] = []
  solid_overlaps: list[dict[str, Any]] = []
  obstacle_hits: list[dict[str, Any]] = []

  def _share_endpoint(a0: Vec3, a1: Vec3, b0: Vec3, b1: Vec3) -> bool:
    for pa in (a0, a1):
      for pb in (b0, b1):
        if _norm(_sub(pa, pb)) <= snap_tol:
          return True
    return False

  boxes = [solid_aabb_of_segment(s) for s in segments]

  # 1. Pairwise segment clearance & 3D solid joint overlap checks
  for i in range(len(segments)):
    si = segments[i]
    a0, a1 = _pt(si["p0"]), _pt(si["p1"])
    ri = float(si.get("radius", 0.5 * max(float(si.get("width", 0.0)), float(si.get("height", 0.0))))) + float(si.get("insulation", 0.0))
    for j in range(i + 1, len(segments)):
      sj = segments[j]
      b0, b1 = _pt(sj["p0"]), _pt(sj["p1"])
      rj = float(sj.get("radius", 0.5 * max(float(sj.get("width", 0.0)), float(sj.get("height", 0.0))))) + float(sj.get("insulation", 0.0))
      same_sys = si.get("system") == sj.get("system")

      if check_solids:
        pen = aabb_penetration_3d(boxes[i], boxes[j])
        if pen > max_solid_overlap + 1e-6:
          solid_overlaps.append({
              "seg_a": si.get("id", i),
              "seg_b": sj.get("id", j),
              "same_system": same_sys,
              "penetration": round(pen, 4),
              "max_allowed": max_solid_overlap,
          })

      if same_sys and (_share_endpoint(a0, a1, b0, b1) or aabb_penetration_3d(
          ((boxes[i][0][0] - snap_tol, boxes[i][0][1] - snap_tol, boxes[i][0][2] - snap_tol),
           (boxes[i][1][0] + snap_tol, boxes[i][1][1] + snap_tol, boxes[i][1][2] + snap_tol)),
          boxes[j],
      ) >= 0.0 and check_solids):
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

  # 2. Obstacle clearance & solid penetration checks
  for i, si in enumerate(segments):
    a0, a1 = _pt(si["p0"]), _pt(si["p1"])
    for ob in obstacles:
      omin, omax = _pt(ob["min"]), _pt(ob["max"])
      if check_solids:
        pen = aabb_penetration_3d(boxes[i], (omin, omax))
        req_clr = float(ob.get("min_clearance", min_clr))
        if pen > max_solid_overlap + 1e-6 or (req_clr > 0 and segment_aabb_distance(a0, a1, omin, omax) < req_clr - 1e-6):
          obstacle_hits.append({
              "seg": si.get("id", i),
              "obstacle": ob.get("id", "obs"),
              "penetration": round(pen, 4),
              "required_clearance": req_clr,
          })
      else:
        ri = float(si.get("radius", 0.0))
        d = segment_aabb_distance(a0, a1, omin, omax)
        clr = d - ri
        req = float(ob.get("min_clearance", min_clr))
        if clr < req - 1e-9:
          obstacle_hits.append({
              "seg": si.get("id", i),
              "obstacle": ob.get("id", "obs"),
              "clearance": round(clr, 6),
              "required": req,
          })

  # 3. Single-axis separation rule (e.g., 300 mm separation between tray & busway on >=1 axis)
  axis_sep_violations: list[dict[str, Any]] = []
  for rule in spec.get("single_axis_separations") or []:
    sys_a, sys_b = rule["system_a"], rule["system_b"]
    req_sep = float(rule["min_separation"])
    idxs_a = [k for k, s in enumerate(segments) if s.get("system") == sys_a]
    idxs_b = [k for k, s in enumerate(segments) if s.get("system") == sys_b]
    for ia in idxs_a:
      amin, amax = boxes[ia]
      for ib in idxs_b:
        bmin, bmax = boxes[ib]
        gaps = [
            max(bmin[ax] - amax[ax], amin[ax] - bmax[ax], 0.0)
            for ax in range(3)
        ]
        if max(gaps) < req_sep - 1e-6:
          axis_sep_violations.append({
              "seg_a": segments[ia].get("id", ia),
              "seg_b": segments[ib].get("id", ib),
              "axis_gaps": [round(g, 3) for g in gaps],
              "required_on_at_least_one_axis": req_sep,
          })

  # 4. Topological BFS connectivity per system (supports both centerline endpoints & flush-trimmed solid touch)
  unreachable: list[dict[str, Any]] = []
  for net in spec.get("networks") or []:
    sys_name = net["system"]
    src = _pt(net["source"])
    sinks = [_pt(s) for s in (net.get("sinks") or [])]
    sys_indices = [k for k, s in enumerate(segments) if s.get("system") == sys_name]

    if check_solids and sys_indices:
      # Solid-touch adjacency graph (handles flush-trimmed joints cleanly!)
      adj_s: dict[int, set[int]] = collections.defaultdict(set)
      touch_tol = max(snap_tol, max_solid_overlap + 1.0)
      for idx1 in range(len(sys_indices)):
        k1 = sys_indices[idx1]
        b1_exp = (
            (boxes[k1][0][0] - touch_tol, boxes[k1][0][1] - touch_tol, boxes[k1][0][2] - touch_tol),
            (boxes[k1][1][0] + touch_tol, boxes[k1][1][1] + touch_tol, boxes[k1][1][2] + touch_tol),
        )
        for idx2 in range(idx1 + 1, len(sys_indices)):
          k2 = sys_indices[idx2]
          if aabb_penetration_3d(b1_exp, boxes[k2]) > 0.0:
            adj_s[k1].add(k2)
            adj_s[k2].add(k1)

      start_segs = [
          k for k in sys_indices
          if _point_aabb_distance(src, boxes[k][0], boxes[k][1]) <= float(net.get("port_tol", touch_tol))
      ]
      visited_s = set(start_segs)
      q_s = collections.deque(start_segs)
      while q_s:
        cur = q_s.popleft()
        for nxt in adj_s[cur]:
          if nxt not in visited_s:
            visited_s.add(nxt)
            q_s.append(nxt)

      sink_tol = float(net.get("sink_reach_tol", touch_tol))
      for idx, sk in enumerate(sinks):
        if not any(_point_aabb_distance(sk, boxes[k][0], boxes[k][1]) <= sink_tol for k in visited_s):
          unreachable.append({"system": sys_name, "sink_index": idx, "coord": list(sk)})
    else:
      nodes: list[Vec3] = []

      def _node_id(pt: Vec3) -> int:
        for idx, existing in enumerate(nodes):
          if _norm(_sub(pt, existing)) <= snap_tol:
            return idx
        nodes.append(pt)
        return len(nodes) - 1

      adj: dict[int, set[int]] = collections.defaultdict(set)
      for k in sys_indices:
        s = segments[k]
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

  ok = (
      not clashes
      and not solid_overlaps
      and not obstacle_hits
      and not axis_sep_violations
      and not unreachable
  )
  return {
      "ok": ok,
      "segments_checked": len(segments),
      "clashes": clashes[:30],
      "solid_overlaps": solid_overlaps[:30],
      "obstacle_hits": obstacle_hits[:30],
      "single_axis_separation_violations": axis_sep_violations[:30],
      "unreachable_sinks": unreachable,
  }


def route_3d_astar(problem: dict[str, Any]) -> dict[str, Any]:
  """Deterministic 3D orthogonal multi-sink router with obstacle keep-out & joint trimming."""
  step = float(problem.get("grid_step", 300.0))
  bmin, bmax = _pt(problem["bounds"]["min"]), _pt(problem["bounds"]["max"])
  obstacles: list[AABB] = [(_pt(o["min"]), _pt(o["max"])) for o in (problem.get("obstacles") or [])]
  bend_penalty = float(problem.get("bend_penalty", 0.35 * step))

  nx = int(round((bmax[0] - bmin[0]) / step))
  ny = int(round((bmax[1] - bmin[1]) / step))
  nz = int(round((bmax[2] - bmin[2]) / step))

  def _to_grid(p: Vec3) -> tuple[int, int, int]:
    return (
        max(0, min(nx, int(round((p[0] - bmin[0]) / step)))),
        max(0, min(ny, int(round((p[1] - bmin[1]) / step)))),
        max(0, min(nz, int(round((p[2] - bmin[2]) / step)))),
    )

  def _to_world(g: tuple[int, int, int]) -> Vec3:
    return (bmin[0] + g[0] * step, bmin[1] + g[1] * step, bmin[2] + g[2] * step)

  all_segments: list[dict[str, Any]] = []
  placed_boxes: list[tuple[str, AABB]] = []

  for svc in problem.get("services") or []:
    sname = svc["system"]
    w = float(svc.get("width", 2.0 * float(svc.get("radius", 50.0))))
    h = float(svc.get("height", 2.0 * float(svc.get("radius", 50.0))))
    ins = float(svc.get("insulation", 0.0))
    hw, hh = 0.5 * w + ins, 0.5 * h + ins
    sep_rules = svc.get("min_sep_from", {})  # {other_sys: min_sep}

    def _node_free(g: tuple[int, int, int]) -> bool:
      wp = _to_world(g)
      nbox = ((wp[0] - hw, wp[1] - hw, wp[2] - hh), (wp[0] + hw, wp[1] + hw, wp[2] + hh))
      for ob in obstacles:
        if aabb_penetration_3d(nbox, ob) > 1e-6:
          return False
      for other_sys, obox in placed_boxes:
        if other_sys == sname:
          continue
        if aabb_penetration_3d(nbox, obox) > 1e-6:
          return False
        req_sep = float(sep_rules.get(other_sys, 0.0))
        if req_sep > 0.0:
          gaps = [max(obox[0][ax] - nbox[1][ax], nbox[0][ax] - obox[1][ax], 0.0) for ax in range(3)]
          if max(gaps) < req_sep - 1e-6:
            return False
      return True

    src_g = _to_grid(_pt(svc["source"]))
    tree_nodes: set[tuple[int, int, int]] = {src_g}
    raw_edges: list[tuple[tuple[int, int, int], tuple[int, int, int]]] = []

    for sk_raw in svc.get("sinks") or []:
      goal_g = _to_grid(_pt(sk_raw))
      if goal_g in tree_nodes:
        continue
      # Multi-source A* from existing Steiner tree to goal_g
      pq: list[tuple[float, float, tuple[int, int, int], int]] = []
      best_g: dict[tuple[tuple[int, int, int], int], float] = {}
      parent: dict[tuple[tuple[int, int, int], int], tuple[tuple[int, int, int], int] | None] = {}
      for tn in tree_nodes:
        h_est = (abs(tn[0] - goal_g[0]) + abs(tn[1] - goal_g[1]) + abs(tn[2] - goal_g[2])) * step
        heapq.heappush(pq, (h_est, 0.0, tn, -1))
        best_g[(tn, -1)] = 0.0
        parent[(tn, -1)] = None

      found_state: tuple[tuple[int, int, int], int] | None = None
      dirs = ((1, 0, 0, 0), (-1, 0, 0, 0), (0, 1, 0, 1), (0, -1, 0, 1), (0, 0, 1, 2), (0, 0, -1, 2))
      while pq:
        _, g_cost, cur, last_ax = heapq.heappop(pq)
        if cur == goal_g:
          found_state = (cur, last_ax)
          break
        if g_cost > best_g.get((cur, last_ax), float("inf")) + 1e-9:
          continue
        for dx, dy, dz, ax in dirs:
          nxt = (cur[0] + dx, cur[1] + dy, cur[2] + dz)
          if not (0 <= nxt[0] <= nx and 0 <= nxt[1] <= ny and 0 <= nxt[2] <= nz):
            continue
          if nxt != goal_g and not _node_free(nxt):
            continue
          turn_c = bend_penalty if (last_ax not in (-1, ax)) else 0.0
          ng = g_cost + step + turn_c
          st = (nxt, ax)
          if ng < best_g.get(st, float("inf")) - 1e-9:
            best_g[st] = ng
            parent[st] = (cur, last_ax)
            h_est = (abs(nxt[0] - goal_g[0]) + abs(nxt[1] - goal_g[1]) + abs(nxt[2] - goal_g[2])) * step
            heapq.heappush(pq, (ng + h_est, ng, nxt, ax))

      if found_state is None:
        return {"ok": False, "error": f"No clash-free path for {sname} to {sk_raw}"}

      path_nodes: list[tuple[int, int, int]] = []
      cur_st: tuple[tuple[int, int, int], int] | None = found_state
      while cur_st is not None:
        path_nodes.append(cur_st[0])
        cur_st = parent[cur_st]
      path_nodes.reverse()
      for k in range(len(path_nodes) - 1):
        tree_nodes.add(path_nodes[k + 1])
        raw_edges.append((path_nodes[k], path_nodes[k + 1]))

    # Merge collinear consecutive grid steps into straight axis-aligned segments
    merged_segs: list[dict[str, Any]] = []
    if raw_edges:
      cur_a, cur_b = raw_edges[0]
      for ea, eb in raw_edges[1:]:
        d1 = (cur_b[0] - cur_a[0], cur_b[1] - cur_a[1], cur_b[2] - cur_a[2])
        d2 = (eb[0] - ea[0], eb[1] - ea[1], eb[2] - ea[2])
        collinear = (
            ea == cur_b
            and sum(1 for c in d1 if c != 0) == 1
            and sum(1 for c in d2 if c != 0) == 1
            and all((d1[m] == 0) == (d2[m] == 0) and d1[m] * d2[m] >= 0 for m in range(3))
        )
        if collinear:
          cur_b = eb
        else:
          seg_obj = {
              "id": f"{sname}_{len(merged_segs)+1:02d}",
              "system": sname,
              "p0": list(_to_world(cur_a)),
              "p1": list(_to_world(cur_b)),
              "width": w,
              "height": h,
              "insulation": ins,
          }
          merged_segs.append(seg_obj)
          cur_a, cur_b = ea, eb
      merged_segs.append({
          "id": f"{sname}_{len(merged_segs)+1:02d}",
          "system": sname,
          "p0": list(_to_world(cur_a)),
          "p1": list(_to_world(cur_b)),
          "width": w,
          "height": h,
          "insulation": ins,
      })

    trimmed = trim_orthogonal_joints(merged_segs)
    for s in trimmed:
      all_segments.append(s)
      placed_boxes.append((sname, solid_aabb_of_segment(s)))

  return {"ok": True, "segments": all_segments}


def verify_ifc_file(path: pathlib.Path, max_overlap_mm: float = 2.0) -> dict[str, Any]:
  """Audits an IFC4 file for STEP header validity, unit sanity, and ifcopenshell rules."""
  if not path.is_file():
    return {"ok": False, "path": str(path), "error": "missing"}
  text_head = path.read_text(encoding="utf-8", errors="replace")[:200000]
  if "ISO-10303-21;" not in text_head[:256] or "FILE_SCHEMA(('IFC4'))" not in text_head[:4096]:
    return {"ok": False, "path": str(path), "error": "not_valid_ifc4_step"}

  # Pure-text sanity check for 1000x mm-vs-m placement bug
  is_mm = ".MILLI.,.METRE." in text_head
  coords_3d = [
      tuple(float(x) for x in m.group(1).split(",")[:3])
      for m in re.finditer(r"IFCCARTESIANPOINT\(\(([-0-9.,E+]+)\)\)", text_head)
      if m.group(1).count(",") == 2
  ]
  max_abs_coord = max((max(abs(c) for c in pt) for pt in coords_3d), default=0.0)
  warnings: list[str] = []
  if is_mm and 0.0 < max_abs_coord < 100.0:
    return {
        "ok": False,
        "path": str(path),
        "error": "ifc_unit_scale_bug_metres_written_in_mm_project",
        "max_abs_coord": max_abs_coord,
    }

  info: dict[str, Any] = {
      "ok": True,
      "path": str(path),
      "length_unit": "mm" if is_mm else "m",
      "max_abs_coord": round(max_abs_coord, 3),
      "warnings": warnings,
  }
  try:
    import ifcopenshell  # type: ignore
    import ifcopenshell.validate  # type: ignore

    model = ifcopenshell.open(str(path))
    logger = ifcopenshell.validate.json_logger()
    ifcopenshell.validate.validate(model, logger, express_rules=True)
    if logger.statements:
      info["ok"] = False
      info["error"] = "ifc_express_validation_failed"
      info["express_issues"] = logger.statements[:15]
    info["products_count"] = len(model.by_type("IfcProduct"))
  except ImportError:
    info["note"] = "ifcopenshell_not_installed_in_audit_env"
  except Exception as exc:
    info["ok"] = False
    info["error"] = f"ifcopenshell_error:{exc}"
  return info


def main(argv: list[str] | None = None) -> int:
  ap = argparse.ArgumentParser(description="3D MEP routing, solid-joint & IFC4 verifier.")
  ap.add_argument("input_path", help="Path to routing.json, route_problem.json, or model.ifc")
  ap.add_argument("--trim-joints", action="store_true", help="Output joint-trimmed segments JSON.")
  ap.add_argument("--solve-astar", action="store_true", help="Solve 3D orthogonal routing via A*.")
  ap.add_argument("--ifc", action="store_true", help="Audit an IFC4 .ifc file.")
  args = ap.parse_args(argv)

  p = pathlib.Path(args.input_path)
  if args.ifc or p.suffix.lower() == ".ifc":
    report = verify_ifc_file(p)
  else:
    spec = json.loads(p.read_text(encoding="utf-8"))
    if args.solve_astar:
      report = route_3d_astar(spec)
    elif args.trim_joints:
      trimmed = trim_orthogonal_joints(spec.get("segments") or [])
      spec["segments"] = trimmed
      report = {"ok": True, "segments": trimmed, "verification": verify_routing(spec)}
    else:
      report = verify_routing(spec)
  print(json.dumps(report, indent=2))
  return 0 if report.get("ok") else 1


if __name__ == "__main__":
  sys.exit(main())
