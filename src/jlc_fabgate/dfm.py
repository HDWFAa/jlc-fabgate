"""Pure-stdlib PCB physical & manufacturing DFM geometry checker (v5.0 Stage A).

Five deterministic rules with zero third-party dependencies:
- DFM-01 `EDGE_CLEARANCE`: pad/via copper-to-board-edge clearance & out-of-board check
- DFM-02 `OUTLINE_INTEGRITY`: Layer 11 outline closure & multi-loop check (0.05 mm snap tolerance)
- DFM-03 `POWER_TRACE_AMPACITY`: power-net minimum trace width & IPC-2221 ΔT=10°C/20°C ampacity
- DFM-04 `ROUTING_CONNECTIVITY`: floating single-pad nets, unrouted nets & Union-Find island check
  (including curved & multi-subpath/holed `POURED.pourFill` under even-odd fill rule)
- DFM-05 `CROSS_NET_CLEARANCE`: same-layer different-net short circuit & minimum copper clearance
  among tracks, pads, and vias using spatial hash grid + exact 4-primitive distances

Known coverage boundaries (MUST NOT replace native EDA DRC):
- `pour_to_other_net_clearance`, `solder_mask_bridge`, and `silkscreen_over_pad` are NOT checked.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .parser import (
    POUR_ARC_MAX_SAG_MM,
    THROUGH_VIA_TYPES,
    _analyze_region_topology,
    _is_finite_num,
    _parse_optional_layer_id,
    _segments_intersect_2d,
)
from .validation import NATIVE_DRC_REQUIRED_NOTICE, UNCOVERED_CHECKS, validate_order_config

OUTLINE_SNAP_TOL_MM = 0.05
OUTLINE_MIN_AREA_MM2 = 1e-4
EDGE_FAIL_MM = 0.30
EDGE_WARN_MM = 0.50
POWER_WARN_MIN_MIL = 10.0
CROSS_NET_SHORT_TOL_MM = 0.001
CROSS_NET_CLEARANCE_FAIL_MM = 0.0889  # 3.5 mil (JLC 2026 standard min spacing)
CROSS_NET_CLEARANCE_WARN_MM = 0.127   # 5.0 mil (tight spacing review band)
SPATIAL_CELL_SIZE_MM = 1.0
EPS = 1e-6

POWER_NET_RE = re.compile(
    r"^(?:\+?\d+(?:\.\d+)?V\d*(?:_[A-Z0-9]+)?|V(?:CC|DD|BUS|IN|BAT|SYS|PP|SS|3P3|5P0|1V8|3V3|5V)\w*|"
    r"[ADPG]?VDD\w*|[ADPG]?VSS\w*|[ADPG]?GND(?:_[A-Z0-9]+)?|[A-Z0-9]+_GND|PWR\w*)$",
    re.IGNORECASE,
)

NC_NET_RE = re.compile(r"^(?:NC|DNC|NO_?CONNECT|UNCONNECTED|UNUSED)(?:[_\-\d].*)?$", re.IGNORECASE)


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1


def _point_to_segment_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    denom = dx * dx + dy * dy
    if denom <= 1e-18:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / denom
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _segments_intersect(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> bool:
    return _segments_intersect_2d(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2)


def _segment_to_segment_dist(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> float:
    if _segments_intersect(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
        return 0.0
    return min(
        _point_to_segment_dist(ax1, ay1, bx1, by1, bx2, by2),
        _point_to_segment_dist(ax2, ay2, bx1, by1, bx2, by2),
        _point_to_segment_dist(bx1, by1, ax1, ay1, ax2, ay2),
        _point_to_segment_dist(bx2, by2, ax1, ay1, ax2, ay2),
    )


def _point_in_segments_even_odd(px: float, py: float, segs: list[tuple[float, float, float, float]]) -> bool:
    """Even-odd ray casting test across a collection of closed-loop segments."""
    inside = False
    for x1, y1, x2, y2 in segs:
        if (y1 > py) != (y2 > py):
            x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_int:
                inside = not inside
    return inside


def _pad_corners_mm(pad: dict[str, Any]) -> list[tuple[float, float]]:
    cx = float(pad["cx_mm"])
    cy = float(pad["cy_mm"])
    hw = float(pad.get("width_mm") or 0.0) / 2.0
    hh = float(pad.get("height_mm") or 0.0) / 2.0
    rot = math.radians(float(pad.get("rot_deg") or 0.0))
    ca, sa = math.cos(rot), math.sin(rot)
    out: list[tuple[float, float]] = []
    for lx, ly in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)):
        out.append((cx + lx * ca - ly * sa, cy + lx * sa + ly * ca))
    return out


def _pad_local_frame(pad: dict[str, Any]) -> tuple[float, float, float, float, float, float]:
    cx = float(pad["cx_mm"])
    cy = float(pad["cy_mm"])
    hw = max(0.0, float(pad.get("width_mm") or 0.0) / 2.0)
    hh = max(0.0, float(pad.get("height_mm") or 0.0) / 2.0)
    rot = math.radians(float(pad.get("rot_deg") or 0.0))
    return cx, cy, math.cos(rot), math.sin(rot), hw, hh


def _world_to_local(px: float, py: float, cx: float, cy: float, ca: float, sa: float) -> tuple[float, float]:
    dx, dy = px - cx, py - cy
    return dx * ca + dy * sa, -dx * sa + dy * ca


def _local_to_world(lx: float, ly: float, cx: float, cy: float, ca: float, sa: float) -> tuple[float, float]:
    return cx + lx * ca - ly * sa, cy + lx * sa + ly * ca


def _pad_shape_kind(pad: dict[str, Any]) -> str:
    shape = str(pad.get("shape") or "rect").lower()
    if shape == "circle" and float(pad.get("radius_mm") or 0.0) > 0.0:
        return "circle"
    if shape == "oval":
        return "oval"
    if shape == "ellipse":
        return "ellipse"
    return "rect"


def _pad_stadium_segment(pad: dict[str, Any]) -> tuple[float, float, float, float, float]:
    """Return `(ax, ay, bx, by, radius)` for an oblong/stadium (OVAL / w!=h ELLIPSE) pad in world mm."""
    cx, cy, ca, sa, hw, hh = _pad_local_frame(pad)
    if hw >= hh:
        r = hh
        s = hw - hh
        ax, ay = _local_to_world(-s, 0.0, cx, cy, ca, sa)
        bx, by = _local_to_world(s, 0.0, cx, cy, ca, sa)
    else:
        r = hw
        s = hh - hw
        ax, ay = _local_to_world(0.0, -s, cx, cy, ca, sa)
        bx, by = _local_to_world(0.0, s, cx, cy, ca, sa)
    return ax, ay, bx, by, r


def _point_to_ellipse_dist_local(px: float, py: float, a: float, b: float) -> float:
    """Exact Euclidean distance from `(px, py)` to axis-aligned ellipse `(x/a)^2+(y/b)^2 <= 1`."""
    if a <= 1e-12 and b <= 1e-12:
        return math.hypot(px, py)
    if a <= 1e-12:
        return _point_to_segment_dist(px, py, 0.0, -b, 0.0, b)
    if b <= 1e-12:
        return _point_to_segment_dist(px, py, -a, 0.0, a, 0.0)
    x, y = abs(px), abs(py)
    if (x * x) / (a * a) + (y * y) / (b * b) <= 1.0:
        return 0.0
    # Unique positive root t of f(t) = (a*x/(a^2+t))^2 + (b*y/(b^2+t))^2 - 1 = 0 (strictly decreasing).
    a2, b2 = a * a, b * b
    ax, by = a * x, b * y
    lo = 0.0
    hi = max(ax, by) + max(a2, b2)
    while (ax / (a2 + hi)) ** 2 + (by / (b2 + hi)) ** 2 > 1.0:
        hi *= 2.0
    for _ in range(80):
        mid = (lo + hi) * 0.5
        val = (ax / (a2 + mid)) ** 2 + (by / (b2 + mid)) ** 2
        if val > 1.0:
            lo = mid
        else:
            hi = mid
        if hi - lo <= 1e-14 * (1.0 + hi):
            break
    t = (lo + hi) * 0.5
    qx = (a2 * x) / (a2 + t)
    qy = (b2 * y) / (b2 + t)
    return math.hypot(x - qx, y - qy)


def _segment_to_ellipse_dist(x1: float, y1: float, x2: float, y2: float, pad: dict[str, Any]) -> float:
    """Exact minimum Euclidean distance from segment `[p1, p2]` to a rotated ellipse pad."""
    cx, cy, ca, sa, a, b = _pad_local_frame(pad)
    if a <= 1e-12 or b <= 1e-12:
        ax, ay = _local_to_world(-a, -b, cx, cy, ca, sa)
        bx, by = _local_to_world(a, b, cx, cy, ca, sa)
        return _segment_to_segment_dist(x1, y1, x2, y2, ax, ay, bx, by)
    lx1, ly1 = _world_to_local(x1, y1, cx, cy, ca, sa)
    lx2, ly2 = _world_to_local(x2, y2, cx, cy, ca, sa)

    # 1) Check exact intersection/containment by mapping ellipse to the unit circle.
    sx1, sy1 = lx1 / a, ly1 / b
    sx2, sy2 = lx2 / a, ly2 / b
    if _point_to_segment_dist(0.0, 0.0, sx1, sy1, sx2, sy2) <= 1.0:
        return 0.0

    # 2) Closest point on the infinite line via ellipse support function h(n) = sqrt((a*nx)^2+(b*ny)^2).
    dx, dy = lx2 - lx1, ly2 - ly1
    seg_len = math.hypot(dx, dy)
    best = min(_point_to_ellipse_dist_local(lx1, ly1, a, b), _point_to_ellipse_dist_local(lx2, ly2, a, b))
    if seg_len > 1e-12:
        nx, ny = -dy / seg_len, dx / seg_len
        signed = nx * lx1 + ny * ly1
        if signed < 0.0:
            nx, ny, signed = -nx, -ny, -signed
        supp = math.hypot(a * nx, b * ny)
        line_dist = signed - supp
        if line_dist < best:
            # Support point on ellipse facing the line: (a^2*nx, b^2*ny) / supp.
            qx = (a * a * nx) / supp
            qy = (b * b * ny) / supp
            # Project support point onto the segment parameter t in [0, 1].
            t = ((qx - lx1) * dx + (qy - ly1) * dy) / (seg_len * seg_len)
            if 0.0 <= t <= 1.0:
                best = max(0.0, line_dist)
    return best


def _pad_aabb_mm(pad: dict[str, Any]) -> tuple[float, float, float, float]:
    return float(pad["min_x_mm"]), float(pad["min_y_mm"]), float(pad["max_x_mm"]), float(pad["max_y_mm"])


def _point_in_pad(px: float, py: float, pad: dict[str, Any], tol: float = 0.0) -> bool:
    """Return True if `(px, py)` lies inside `pad` (shrunk by `tol < 0` or expanded by `tol > 0`)."""
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
        r = float(pad["radius_mm"])
        return math.hypot(px - cx, py - cy) <= max(0.0, r + tol) if r + tol >= 0.0 else False
    if kind == "oval":
        ax, ay, bx, by, r = _pad_stadium_segment(pad)
        eff = r + tol
        return eff >= 0.0 and _point_to_segment_dist(px, py, ax, ay, bx, by) <= eff
    if kind == "ellipse":
        cx, cy, ca, sa, a, b = _pad_local_frame(pad)
        lx, ly = _world_to_local(px, py, cx, cy, ca, sa)
        if tol >= 0.0:
            return _point_to_ellipse_dist_local(lx, ly, a, b) <= tol
        if a <= 1e-12 or b <= 1e-12:
            return False
        if (lx * lx) / (a * a) + (ly * ly) / (b * b) >= 1.0:
            return False
        # Distance to ellipse boundary >= |tol|: verify via local inward clearance sampling? Wait:
        # for an ellipse, exact distance from interior point to boundary also uses the negative Lagrange root.
        # Compute exact interior boundary clearance by binary-searching the negative branch (-min(a^2,b^2), 0].
        x, y = abs(lx), abs(ly)
        if b > a:
            a, b = b, a
            x, y = y, x
        a2, b2 = a * a, b * b
        if x <= 1e-12 and y <= 1e-12:
            return b >= -tol
        if x <= 1e-12:
            d_in = b - y
        elif y <= 1e-12:
            if x >= (a2 - b2) / a:
                d_in = a - x
            else:
                qx = a2 * x / (a2 - b2)
                qy = b * math.sqrt(max(0.0, 1.0 - (qx * qx) / a2))
                d_in = math.hypot(x - qx, qy)
        else:
            ax, by = a * x, b * y
            lo = -b2 + 1e-15
            hi = 0.0
            for _ in range(80):
                mid = (lo + hi) * 0.5
                val = (ax / (a2 + mid)) ** 2 + (by / (b2 + mid)) ** 2
                if val > 1.0:
                    lo = mid
                else:
                    hi = mid
                if hi - lo <= 1e-14 * (1.0 + abs(mid)):
                    break
            t = (lo + hi) * 0.5
            qx = (a2 * x) / (a2 + t)
            qy = (b2 * y) / (b2 + t)
            d_in = math.hypot(x - qx, y - qy)
        return d_in >= -tol
    # Exact rotated rectangle
    cx, cy, ca, sa, hw, hh = _pad_local_frame(pad)
    lx, ly = _world_to_local(px, py, cx, cy, ca, sa)
    return abs(lx) <= hw + tol and abs(ly) <= hh + tol


def _pad_to_point_dist(pad: dict[str, Any], px: float, py: float) -> float:
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        return max(0.0, math.hypot(px - float(pad["cx_mm"]), py - float(pad["cy_mm"])) - float(pad["radius_mm"]))
    if kind == "oval":
        ax, ay, bx, by, r = _pad_stadium_segment(pad)
        return max(0.0, _point_to_segment_dist(px, py, ax, ay, bx, by) - r)
    if kind == "ellipse":
        cx, cy, ca, sa, a, b = _pad_local_frame(pad)
        lx, ly = _world_to_local(px, py, cx, cy, ca, sa)
        return _point_to_ellipse_dist_local(lx, ly, a, b)
    cx, cy, ca, sa, hw, hh = _pad_local_frame(pad)
    lx, ly = _world_to_local(px, py, cx, cy, ca, sa)
    dx = max(abs(lx) - hw, 0.0)
    dy = max(abs(ly) - hh, 0.0)
    return math.hypot(dx, dy)


def _pad_to_segment_dist(pad: dict[str, Any], x1: float, y1: float, x2: float, y2: float) -> float:
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        return max(0.0, _point_to_segment_dist(float(pad["cx_mm"]), float(pad["cy_mm"]), x1, y1, x2, y2) - float(pad["radius_mm"]))
    if kind == "oval":
        ax, ay, bx, by, r = _pad_stadium_segment(pad)
        return max(0.0, _segment_to_segment_dist(x1, y1, x2, y2, ax, ay, bx, by) - r)
    if kind == "ellipse":
        return _segment_to_ellipse_dist(x1, y1, x2, y2, pad)
    corners = _pad_corners_mm(pad)
    if _point_in_pad(x1, y1, pad) or _point_in_pad(x2, y2, pad):
        return 0.0
    best = float("inf")
    for i in range(4):
        p1, p2 = corners[i], corners[(i + 1) % 4]
        d = _segment_to_segment_dist(x1, y1, x2, y2, p1[0], p1[1], p2[0], p2[1])
        if d < best:
            best = d
            if best <= 1e-12:
                return 0.0
    return best


def _pad_support(pad: dict[str, Any], dx: float, dy: float) -> tuple[float, float]:
    """Exact convex support point of `pad` in direction `(dx, dy)`."""
    nlen = math.hypot(dx, dy)
    if nlen <= 1e-15:
        return float(pad["cx_mm"]), float(pad["cy_mm"])
    nx, ny = dx / nlen, dy / nlen
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        r = float(pad["radius_mm"])
        return float(pad["cx_mm"]) + nx * r, float(pad["cy_mm"]) + ny * r
    if kind == "oval":
        ax, ay, bx, by, r = _pad_stadium_segment(pad)
        ex, ey = (ax, ay) if (ax * nx + ay * ny) >= (bx * nx + by * ny) else (bx, by)
        return ex + nx * r, ey + ny * r
    cx, cy, ca, sa, hw, hh = _pad_local_frame(pad)
    lnx, lny = nx * ca + ny * sa, -nx * sa + ny * ca
    if kind == "ellipse":
        denom = math.hypot(hw * lnx, hh * lny)
        if denom <= 1e-15:
            return cx, cy
        lx, ly = (hw * hw * lnx) / denom, (hh * hh * lny) / denom
        return _local_to_world(lx, ly, cx, cy, ca, sa)
    lx = hw if lnx >= 0.0 else -hw
    ly = hh if lny >= 0.0 else -hh
    return _local_to_world(lx, ly, cx, cy, ca, sa)


def _gjk_min_dist_pads(pad_a: dict[str, Any], pad_b: dict[str, Any]) -> float:
    """Exact 2D GJK minimum Euclidean distance between two convex pads (returns 0.0 if intersecting)."""

    def support(dx: float, dy: float) -> tuple[float, float]:
        ax, ay = _pad_support(pad_a, dx, dy)
        bx, by = _pad_support(pad_b, -dx, -dy)
        return ax - bx, ay - by

    def closest_to_origin_on_seg(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float, float]:
        abx, aby = b[0] - a[0], b[1] - a[1]
        denom = abx * abx + aby * aby
        if denom <= 1e-18:
            return a[0], a[1], 0.0
        t = -(a[0] * abx + a[1] * aby) / denom
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
        return a[0] + t * abx, a[1] + t * aby, t

    def origin_in_triangle(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> bool:
        o1 = _orient(a[0], a[1], b[0], b[1], 0.0, 0.0)
        o2 = _orient(b[0], b[1], c[0], c[1], 0.0, 0.0)
        o3 = _orient(c[0], c[1], a[0], a[1], 0.0, 0.0)
        has_neg = (o1 < -1e-14) or (o2 < -1e-14) or (o3 < -1e-14)
        has_pos = (o1 > 1e-14) or (o2 > 1e-14) or (o3 > 1e-14)
        return not (has_neg and has_pos)

    d = (float(pad_b["cx_mm"]) - float(pad_a["cx_mm"]), float(pad_b["cy_mm"]) - float(pad_a["cy_mm"]))
    if math.hypot(d[0], d[1]) <= 1e-12:
        d = (1.0, 0.0)
    simplex: list[tuple[float, float]] = [support(d[0], d[1])]
    d = (-simplex[0][0], -simplex[0][1])

    for _ in range(128):
        dlen = math.hypot(d[0], d[1])
        if dlen <= 1e-13:
            return 0.0
        dn = (d[0] / dlen, d[1] / dlen)
        p = support(dn[0], dn[1])
        # Current closest point on simplex is c = -d (so c·dn = -dlen).
        # Support point p gives certified duality gap (p - c)·dn = p·dn + dlen >= 0.
        p_dot = p[0] * dn[0] + p[1] * dn[1]
        if p_dot + dlen <= 1e-13 * (1.0 + dlen):
            return max(0.0, dlen)
        simplex.append(p)
        if len(simplex) == 2:
            a, b = simplex[0], simplex[1]
            cx, cy, t = closest_to_origin_on_seg(a, b)
            if math.hypot(cx, cy) <= 1e-13:
                return 0.0
            if t <= 0.0:
                simplex = [a]
            elif t >= 1.0:
                simplex = [b]
            d = (-cx, -cy)
        else:
            a, b, c = simplex[0], simplex[1], simplex[2]
            if origin_in_triangle(a, b, c):
                return 0.0
            c1x, c1y, t1 = closest_to_origin_on_seg(a, c)
            c2x, c2y, t2 = closest_to_origin_on_seg(b, c)
            d1 = math.hypot(c1x, c1y)
            d2 = math.hypot(c2x, c2y)
            if d1 <= d2:
                simplex = [a, c] if (0.0 < t1 < 1.0) else ([a] if t1 <= 0.0 else [c])
                d = (-c1x, -c1y)
            else:
                simplex = [b, c] if (0.0 < t2 < 1.0) else ([b] if t2 <= 0.0 else [c])
                d = (-c2x, -c2y)
    # Fallback return current closest simplex distance.
    if len(simplex) == 1:
        return math.hypot(simplex[0][0], simplex[0][1])
    cx, cy, _ = closest_to_origin_on_seg(simplex[0], simplex[1])
    return math.hypot(cx, cy)


def _obb_to_obb_dist(pad_a: dict[str, Any], pad_b: dict[str, Any]) -> float:
    """Exact minimum edge-to-edge copper distance between two rotated rectangular OBB pads."""
    ca_pts = _pad_corners_mm(pad_a)
    cb_pts = _pad_corners_mm(pad_b)
    if any(_point_in_pad(px, py, pad_b, tol=0.0) for px, py in ca_pts):
        return 0.0
    if any(_point_in_pad(px, py, pad_a, tol=0.0) for px, py in cb_pts):
        return 0.0
    best = float("inf")
    for i in range(4):
        p1, p2 = ca_pts[i], ca_pts[(i + 1) % 4]
        for j in range(4):
            q1, q2 = cb_pts[j], cb_pts[(j + 1) % 4]
            d = _segment_to_segment_dist(p1[0], p1[1], p2[0], p2[1], q1[0], q1[1], q2[0], q2[1])
            if d < best:
                best = d
                if best <= 1e-12:
                    return 0.0
    return best


def _pads_touch(pad_a: dict[str, Any], pad_b: dict[str, Any], tol: float) -> bool:
    """Return True iff the exact copper shapes of `pad_a` and `pad_b` are within `tol` mm."""
    ax1, ay1, ax2, ay2 = _pad_aabb_mm(pad_a)
    bx1, by1, bx2, by2 = _pad_aabb_mm(pad_b)
    if ax2 + tol < bx1 or bx2 + tol < ax1 or ay2 + tol < by1 or by2 + tol < ay1:
        return False
    # Never treat conservative unverified bbox approximations as copper contact.
    if pad_a.get("geometry_approx") == "rotated_rect_bbox_conservative" or pad_b.get("geometry_approx") == "rotated_rect_bbox_conservative":
        return False
    ka, kb = _pad_shape_kind(pad_a), _pad_shape_kind(pad_b)
    if ka == "circle" and kb == "circle":
        d = math.hypot(float(pad_a["cx_mm"]) - float(pad_b["cx_mm"]), float(pad_a["cy_mm"]) - float(pad_b["cy_mm"]))
        return d <= float(pad_a["radius_mm"]) + float(pad_b["radius_mm"]) + tol
    if ka == "oval" and kb == "oval":
        ax, ay, bx, by, ra = _pad_stadium_segment(pad_a)
        cx, cy, dx, dy, rb = _pad_stadium_segment(pad_b)
        return _segment_to_segment_dist(ax, ay, bx, by, cx, cy, dx, dy) <= ra + rb + tol
    if ka == "rect" and kb == "rect":
        return _obb_to_obb_dist(pad_a, pad_b) <= tol
    return _gjk_min_dist_pads(pad_a, pad_b) <= tol


def _point_to_aabb_dist(px: float, py: float, min_x: float, min_y: float, max_x: float, max_y: float) -> float:
    dx = max(min_x - px, 0.0, px - max_x)
    dy = max(min_y - py, 0.0, py - max_y)
    return math.hypot(dx, dy)


def _segment_intersects_or_near_aabb(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    min_x: float,
    min_y: float,
    max_x: float,
    max_y: float,
    tol: float = 0.0,
) -> bool:
    ex1, ey1, ex2, ey2 = min_x - tol, min_y - tol, max_x + tol, max_y + tol
    if (ex1 <= x1 <= ex2 and ey1 <= y1 <= ey2) or (ex1 <= x2 <= ex2 and ey1 <= y2 <= ey2):
        return True
    # Quick reject
    if max(x1, x2) < ex1 or min(x1, x2) > ex2 or max(y1, y2) < ey1 or min(y1, y2) > ey2:
        return False
    edges = (
        (ex1, ey1, ex2, ey1),
        (ex2, ey1, ex2, ey2),
        (ex2, ey2, ex1, ey2),
        (ex1, ey2, ex1, ey1),
    )
    return any(_segments_intersect(x1, y1, x2, y2, bx1, by1, bx2, by2) for bx1, by1, bx2, by2 in edges)


def _analyze_outline_graph(
    outline_segments: list[dict[str, Any]], snap_tol_mm: float = OUTLINE_SNAP_TOL_MM
) -> dict[str, Any]:
    """Cluster outline endpoints with `snap_tol_mm` tolerance and evaluate closure, simplicity & area."""
    valid = [
        (float(s["x1_mm"]), float(s["y1_mm"]), float(s["x2_mm"]), float(s["y2_mm"]))
        for s in outline_segments
        if math.hypot(float(s["x2_mm"]) - float(s["x1_mm"]), float(s["y2_mm"]) - float(s["y1_mm"])) > 1e-6
    ]
    if not valid:
        return {
            "segment_count": 0,
            "is_closed": False,
            "loop_count": 0,
            "open_endpoints": [],
            "closed_segments": [],
            "all_segments": [],
            "duplicate_edge_count": 0,
            "non_simple_vertices": [],
            "self_intersection_count": 0,
            "degenerate_loop_count": 0,
        }

    # Endpoints list: 2 per segment.
    endpoints: list[tuple[float, float]] = []
    for x1, y1, x2, y2 in valid:
        endpoints.append((x1, y1))
        endpoints.append((x2, y2))

    # Build vertex clusters by merging endpoints within snap_tol_mm.
    uf = _UnionFind(len(endpoints))
    # Spatial hash grid to avoid O(N^2) on large outlines while checking 3x3 neighbor cells.
    cell_size = max(snap_tol_mm, 1e-3)
    grid: dict[tuple[int, int], list[int]] = {}
    for idx, (ex, ey) in enumerate(endpoints):
        gx, gy = int(math.floor(ex / cell_size)), int(math.floor(ey / cell_size))
        for nx in (gx - 1, gx, gx + 1):
            for ny in (gy - 1, gy, gy + 1):
                for other in grid.get((nx, ny), ()):
                    ox, oy = endpoints[other]
                    if math.hypot(ex - ox, ey - oy) <= snap_tol_mm:
                        uf.union(idx, other)
        grid.setdefault((gx, gy), []).append(idx)

    clusters: dict[int, list[tuple[float, float]]] = {}
    for idx, pt in enumerate(endpoints):
        clusters.setdefault(uf.find(idx), []).append(pt)
    cluster_ids = {r: i for i, r in enumerate(clusters)}
    cluster_centers: list[tuple[float, float]] = []
    for pts in clusters.values():
        cluster_centers.append((sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)))

    n_verts = len(cluster_centers)
    degree = [0] * n_verts
    comp_uf = _UnionFind(n_verts)
    vert_edges: dict[int, list[tuple[float, float, float, float]]] = {}
    adj: dict[int, list[tuple[int, int]]] = {}
    edge_records: list[tuple[int, int, tuple[float, float, float, float]]] = []
    seen_pairs: set[tuple[int, int]] = set()
    duplicate_edge_count = 0

    for seg_idx, (x1, y1, x2, y2) in enumerate(valid):
        u = cluster_ids[uf.find(seg_idx * 2)]
        v = cluster_ids[uf.find(seg_idx * 2 + 1)]
        if u == v:
            continue
        pair = (u, v) if u < v else (v, u)
        if pair in seen_pairs:
            duplicate_edge_count += 1
        else:
            seen_pairs.add(pair)
        e_idx = len(edge_records)
        edge_records.append((u, v, (x1, y1, x2, y2)))
        degree[u] += 1
        degree[v] += 1
        comp_uf.union(u, v)
        vert_edges.setdefault(u, []).append((x1, y1, x2, y2))
        adj.setdefault(u, []).append((v, e_idx))
        adj.setdefault(v, []).append((u, e_idx))

    # Group vertices by connected component.
    comps: dict[int, list[int]] = {}
    for v in range(n_verts):
        if degree[v] > 0:
            comps.setdefault(comp_uf.find(v), []).append(v)

    open_endpoints: list[dict[str, Any]] = []
    non_simple_vertices: list[dict[str, Any]] = []
    for v in range(n_verts):
        cx, cy = cluster_centers[v]
        if degree[v] % 2 != 0 or degree[v] == 1:
            open_endpoints.append({"x_mm": round(cx, 3), "y_mm": round(cy, 3), "degree": degree[v]})
        elif degree[v] > 2:
            non_simple_vertices.append({"x_mm": round(cx, 3), "y_mm": round(cy, 3), "degree": degree[v]})

    # Detect non-adjacent segment intersections and adjacent collinear backtracks.
    self_intersection_count = 0
    edge_bboxes = [
        (min(s[0], s[2]), min(s[1], s[3]), max(s[0], s[2]), max(s[1], s[3]))
        for _, _, s in edge_records
    ]
    n_edges = len(edge_records)
    for i in range(n_edges):
        ui, vi, si = edge_records[i]
        bi = edge_bboxes[i]
        for j in range(i + 1, n_edges):
            uj, vj, sj = edge_records[j]
            bj = edge_bboxes[j]
            if bi[2] + 1e-9 < bj[0] or bj[2] + 1e-9 < bi[0] or bi[3] + 1e-9 < bj[1] or bj[3] + 1e-9 < bi[1]:
                continue
            shared = {ui, vi} & {uj, vj}
            if len(shared) == 2:
                # Duplicate edge between same vertex pair (already counted in duplicate_edge_count).
                continue
            if len(shared) == 1:
                sv = next(iter(shared))
                other_i = vi if ui == sv else ui
                other_j = vj if uj == sv else uj
                sx, sy = cluster_centers[sv]
                pix, piy = cluster_centers[other_i]
                pjx, pjy = cluster_centers[other_j]
                v1x, v1y = pix - sx, piy - sy
                v2x, v2y = pjx - sx, pjy - sy
                l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                if l1 > 1e-9 and l2 > 1e-9:
                    cross = v1x * v2y - v1y * v2x
                    dot = v1x * v2x + v1y * v2y
                    if abs(cross) <= 1e-7 * l1 * l2 and dot > 0.0:
                        self_intersection_count += 1
                continue
            if _segments_intersect(si[0], si[1], si[2], si[3], sj[0], sj[1], sj[2], sj[3]):
                self_intersection_count += 1

    # Walk each simple degree-2 closed component to compute shoelace area.
    closed_loop_count = 0
    degenerate_loop_count = 0
    closed_segments: list[tuple[float, float, float, float]] = []
    for vs in comps.values():
        if all(degree[v] >= 2 and degree[v] % 2 == 0 for v in vs):
            closed_loop_count += 1
            for v in vs:
                closed_segments.extend(vert_edges.get(v, ()))
            if all(degree[v] == 2 for v in vs) and len(vs) >= 3:
                start = vs[0]
                ordered: list[tuple[float, float]] = [cluster_centers[start]]
                prev_v = -1
                cur_v = start
                used_edges: set[int] = set()
                while True:
                    nxt = None
                    for nb, e_idx in adj.get(cur_v, ()):
                        if e_idx in used_edges:
                            continue
                        if nb == prev_v and len(adj.get(cur_v, ())) > 1:
                            continue
                        nxt = (nb, e_idx)
                        break
                    if nxt is None:
                        break
                    nb, e_idx = nxt
                    used_edges.add(e_idx)
                    if nb == start:
                        break
                    ordered.append(cluster_centers[nb])
                    prev_v, cur_v = cur_v, nb
                    if len(ordered) > len(vs) + 1:
                        break
                if len(ordered) >= 3:
                    area2 = sum(
                        ordered[k][0] * ordered[(k + 1) % len(ordered)][1]
                        - ordered[(k + 1) % len(ordered)][0] * ordered[k][1]
                        for k in range(len(ordered))
                    )
                    if abs(area2) * 0.5 <= OUTLINE_MIN_AREA_MM2:
                        degenerate_loop_count += 1
                else:
                    degenerate_loop_count += 1
            elif all(degree[v] == 2 for v in vs):
                degenerate_loop_count += 1

    is_closed = (
        len(open_endpoints) == 0
        and closed_loop_count >= 1
        and duplicate_edge_count == 0
        and len(non_simple_vertices) == 0
        and self_intersection_count == 0
        and degenerate_loop_count == 0
    )
    return {
        "segment_count": len(valid),
        "is_closed": is_closed,
        "loop_count": closed_loop_count,
        "open_endpoints": open_endpoints,
        "closed_segments": closed_segments,
        "all_segments": valid,
        "duplicate_edge_count": duplicate_edge_count,
        "non_simple_vertices": non_simple_vertices,
        "self_intersection_count": self_intersection_count,
        "degenerate_loop_count": degenerate_loop_count,
    }


def _check_dfm_02_outline(outline_info: dict[str, Any]) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if outline_info["segment_count"] == 0:
        findings.append(
            {
                "code": "OUTLINE_MISSING",
                "severity": "fail",
                "message": "Layer 11（板框层）未检测到任何板框轮廓图元，无法保证铣边成形与板边安全距",
                "evidence": {"segment_count": 0},
            }
        )
        status = "FAIL"
    elif outline_info["open_endpoints"]:
        pts_str = ", ".join(f"({p['x_mm']}, {p['y_mm']}) mm" for p in outline_info["open_endpoints"][:6])
        findings.append(
            {
                "code": "OUTLINE_OPEN_GAP",
                "severity": "fail",
                "message": (
                    f"板框轮廓存在 {len(outline_info['open_endpoints'])} 个未闭合悬挂/奇数度端点"
                    f"（容差 {OUTLINE_SNAP_TOL_MM} mm）：{pts_str}，请闭合板框后再投板"
                ),
                "evidence": {
                    "open_endpoints": outline_info["open_endpoints"],
                    "snap_tolerance_mm": OUTLINE_SNAP_TOL_MM,
                },
            }
        )
        status = "FAIL"
    elif outline_info.get("self_intersection_count", 0) > 0 or outline_info.get("non_simple_vertices"):
        findings.append(
            {
                "code": "OUTLINE_SELF_INTERSECTING",
                "severity": "fail",
                "message": (
                    f"板框轮廓存在自交/重叠加叠或非简单顶点（相交 {outline_info.get('self_intersection_count', 0)} 处、"
                    f"度数>2 顶点 {len(outline_info.get('non_simple_vertices') or [])} 个），请修复为简单闭合环"
                ),
                "evidence": {
                    "self_intersection_count": outline_info.get("self_intersection_count", 0),
                    "non_simple_vertices": outline_info.get("non_simple_vertices") or [],
                },
            }
        )
        status = "FAIL"
    elif (
        outline_info.get("duplicate_edge_count", 0) > 0
        or outline_info.get("degenerate_loop_count", 0) > 0
        or outline_info["loop_count"] == 0
    ):
        findings.append(
            {
                "code": "OUTLINE_DEGENERATE",
                "severity": "fail",
                "message": (
                    f"板框轮廓退化或存在重复/折返边（重复边 {outline_info.get('duplicate_edge_count', 0)} 条、"
                    f"零面积环 {outline_info.get('degenerate_loop_count', 0)} 个），无法形成有效加工外框"
                ),
                "evidence": {
                    "duplicate_edge_count": outline_info.get("duplicate_edge_count", 0),
                    "degenerate_loop_count": outline_info.get("degenerate_loop_count", 0),
                    "loop_count": outline_info["loop_count"],
                },
            }
        )
        status = "FAIL"
    elif outline_info["loop_count"] > 1:
        findings.append(
            {
                "code": "OUTLINE_MULTIPLE_LOOPS",
                "severity": "warn",
                "message": (
                    f"板框层检测到 {outline_info['loop_count']} 个独立闭合环，"
                    "请核对多出的闭合环是否为合法内槽或定位开孔（避免拼版或外框误判）"
                ),
                "evidence": {"loop_count": outline_info["loop_count"]},
            }
        )
        status = "WARN"
    else:
        findings.append(
            {
                "code": "OUTLINE_CLOSED_OK",
                "severity": "info",
                "message": f"板框轮廓完整闭合（共 {outline_info['segment_count']} 段，1 个闭合环）",
                "evidence": {"loop_count": 1, "segment_count": outline_info["segment_count"]},
            }
        )
        status = "PASS"

    return {
        "rule_id": "DFM-02",
        "code": "OUTLINE_INTEGRITY",
        "title": "板框闭合性与轮廓完整性",
        "status": status,
        "findings": findings,
    }


def _parse_arc_spec(raw_spec: Any) -> tuple[float, float, float, float, float] | None:
    if (
        isinstance(raw_spec, (list, tuple))
        and len(raw_spec) == 5
        and all(_is_finite_num(v) for v in raw_spec)
    ):
        cx, cy, r, a0, sw = (float(raw_spec[i]) for i in range(5))
        if r > 0.0:
            return (cx, cy, r, a0, sw)
    return None


def _is_track_arc_unverified(t: dict[str, Any], sag: float) -> bool:
    arc_unv_flag = t.get("arc_unverified")
    return (
        arc_unv_flag is True
        or (arc_unv_flag is False and sag > POUR_ARC_MAX_SAG_MM + 2e-5)
        or (arc_unv_flag is None and sag > POUR_ARC_MAX_SAG_MM + 1e-6)
    )


def _clip_segment_to_closed_outline(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    closed_segs: list[tuple[float, float, float, float]],
) -> tuple[list[tuple[float, float, float, float]], bool]:
    """Clip a 2D line segment to the strict interior of `closed_segs` (even-odd rule).

    Returns `(inside_subsegments, was_clipped_or_excluded)`.
    """
    dx, dy = x2 - x1, y2 - y1
    len_sq = dx * dx + dy * dy
    len_p = math.sqrt(len_sq)
    if len_p <= 1e-9:
        mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
        inside = _point_in_segments_even_odd(mx, my, closed_segs) and all(
            _point_to_segment_dist(mx, my, *s) > EPS for s in closed_segs
        )
        return ([(x1, y1, x2, y2)], False) if inside else ([], True)

    ts: list[float] = [0.0, 1.0]
    t_tol = min(1e-6, max(1e-9, 1e-8 / len_p))
    for ax, ay, bx, by in closed_segs:
        sx, sy = bx - ax, by - ay
        len_s = math.hypot(sx, sy)
        if len_s <= 1e-12:
            if _point_to_segment_dist(ax, ay, x1, y1, x2, y2) <= 1e-8:
                tc = ((ax - x1) * dx + (ay - y1) * dy) / len_sq
                if 0.0 < tc < 1.0:
                    ts.append(tc)
            continue
        denom = dx * sy - dy * sx
        if abs(denom) <= 1e-12 * max(1.0, len_p * len_s):
            perp = abs((ax - x1) * dy - (ay - y1) * dx) / len_p
            if perp <= 1e-7:
                for px, py in ((ax, ay), (bx, by)):
                    tc = ((px - x1) * dx + (py - y1) * dy) / len_sq
                    if 0.0 < tc < 1.0:
                        ts.append(tc)
        else:
            t = ((ax - x1) * sy - (ay - y1) * sx) / denom
            u = ((ax - x1) * dy - (ay - y1) * dx) / denom
            u_tol = min(1e-6, max(1e-9, 1e-8 / len_s))
            if -t_tol <= t <= 1.0 + t_tol and -u_tol <= u <= 1.0 + u_tol:
                tc = max(0.0, min(1.0, t))
                if 0.0 < tc < 1.0:
                    ts.append(tc)

    ts.sort()
    dedup: list[float] = [ts[0]]
    for val in ts[1:]:
        if val - dedup[-1] > 1e-7:
            dedup.append(val)

    kept: list[tuple[float, float, float, float]] = []
    kept_frac = 0.0
    for i in range(len(dedup) - 1):
        ta, tb = dedup[i], dedup[i + 1]
        if tb - ta <= 1e-7:
            continue
        tm = 0.5 * (ta + tb)
        mx, my = x1 + tm * dx, y1 + tm * dy
        if _point_in_segments_even_odd(mx, my, closed_segs) and all(
            _point_to_segment_dist(mx, my, *s) > EPS for s in closed_segs
        ):
            kept.append((x1 + ta * dx, y1 + ta * dy, x1 + tb * dx, y1 + tb * dy))
            kept_frac += tb - ta

    excluded = (not kept) or (kept_frac < 1.0 - 1e-6)
    return kept, excluded


def _clip_arc_to_closed_outline(
    spec: tuple[float, float, float, float, float],
    closed_segs: list[tuple[float, float, float, float]],
) -> tuple[list[tuple[float, float, float, float]], bool]:
    """Clip a circular arc (`cx, cy, r, a0, sweep`) to the strict interior of `closed_segs`."""
    cx, cy, r, a0, sw = spec
    if r <= 1e-12 or abs(sw) <= 1e-12:
        sx, sy = cx + r * math.cos(a0), cy + r * math.sin(a0)
        return _clip_segment_to_closed_outline(sx, sy, sx, sy, closed_segs)

    us: list[float] = [0.0, 1.0]
    two_pi = 2.0 * math.pi

    def _add_angle(theta: float) -> None:
        if sw >= 0.0:
            delta = (theta - a0) % two_pi
            if delta <= sw + 1e-11:
                u = delta / sw
                if 0.0 < u < 1.0:
                    us.append(u)
        else:
            delta = (a0 - theta) % two_pi
            if delta <= (-sw) + 1e-11:
                u = delta / (-sw)
                if 0.0 < u < 1.0:
                    us.append(u)

    for ax, ay, bx, by in closed_segs:
        dx, dy = bx - ax, by - ay
        fx, fy = ax - cx, ay - cy
        aa = dx * dx + dy * dy
        if aa <= 1e-18:
            if abs(math.hypot(fx, fy) - r) <= 1e-7:
                _add_angle(math.atan2(fy, fx))
            continue
        bb = 2.0 * (fx * dx + fy * dy)
        cc = fx * fx + fy * fy - r * r
        disc = bb * bb - 4.0 * aa * cc
        if disc < -1e-12:
            continue
        sd = math.sqrt(max(0.0, disc))
        seg_len = math.sqrt(aa)
        s_tol = min(1e-6, max(1e-9, 1e-8 / seg_len))
        for root_s in ((-bb - sd) / (2.0 * aa), (-bb + sd) / (2.0 * aa)):
            if -s_tol <= root_s <= 1.0 + s_tol:
                sc = max(0.0, min(1.0, root_s))
                ix, iy = ax + sc * dx, ay + sc * dy
                _add_angle(math.atan2(iy - cy, ix - cx))

    us.sort()
    dedup: list[float] = [us[0]]
    for val in us[1:]:
        if val - dedup[-1] > 1e-7:
            dedup.append(val)

    kept: list[tuple[float, float, float, float]] = []
    kept_frac = 0.0
    for i in range(len(dedup) - 1):
        ua, ub = dedup[i], dedup[i + 1]
        if ub - ua <= 1e-7:
            continue
        um = 0.5 * (ua + ub)
        ang_m = a0 + um * sw
        mx, my = cx + r * math.cos(ang_m), cy + r * math.sin(ang_m)
        if _point_in_segments_even_odd(mx, my, closed_segs) and all(
            _point_to_segment_dist(mx, my, *s) > EPS for s in closed_segs
        ):
            sub_sw = sw * (ub - ua)
            # Subdivide long surviving sub-arcs so chord endpoints match the true arc cleanly.
            sub_sag = r * (1.0 - math.cos(min(math.pi, abs(sub_sw) * 0.5)))
            if sub_sag > 0.005:
                max_sag = 0.005
                sin_q = math.sqrt(min(1.0, max_sag / (2.0 * r)))
                n_sub = max(2, min(64, math.ceil(abs(sub_sw) / max(4.0 * math.asin(sin_q), 1e-12))))
            else:
                n_sub = 1
            for k in range(n_sub):
                a_k0 = a0 + (ua + (ub - ua) * (k / n_sub)) * sw
                a_k1 = a0 + (ua + (ub - ua) * ((k + 1) / n_sub)) * sw
                kept.append(
                    (
                        cx + r * math.cos(a_k0),
                        cy + r * math.sin(a_k0),
                        cx + r * math.cos(a_k1),
                        cy + r * math.sin(a_k1),
                    )
                )
            kept_frac += ub - ua

    excluded = (not kept) or (kept_frac < 1.0 - 1e-6)
    return kept, excluded


def _closest_points_between_segments(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> tuple[tuple[float, float], tuple[float, float], float]:
    if _segments_intersect(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
        return (ax1, ay1), (ax1, ay1), 0.0
    cands: list[tuple[float, tuple[float, float], tuple[float, float]]] = []
    for ex, ey in ((ax1, ay1), (ax2, ay2)):
        qx, qy, d = _closest_point_on_seg(ex, ey, bx1, by1, bx2, by2)
        cands.append((d, (ex, ey), (qx, qy)))
    for ex, ey in ((bx1, by1), (bx2, by2)):
        qx, qy, d = _closest_point_on_seg(ex, ey, ax1, ay1, ax2, ay2)
        cands.append((d, (qx, qy), (ex, ey)))
    d, pa, pb = min(cands, key=lambda item: item[0])
    return pa, pb, d


def _closest_point_on_pad_to_point(
    pad: dict[str, Any], px: float, py: float
) -> tuple[float, float, float]:
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
        r = float(pad["radius_mm"])
        dx, dy = px - cx, py - cy
        dc = math.hypot(dx, dy)
        if dc <= r:
            return px, py, 0.0
        qx, qy = cx + dx * r / dc, cy + dy * r / dc
        return qx, qy, dc - r
    if kind == "oval":
        ax, ay, bx, by, r = _pad_stadium_segment(pad)
        sx, sy, dc = _closest_point_on_seg(px, py, ax, ay, bx, by)
        if dc <= r:
            return px, py, 0.0
        qx, qy = sx + (px - sx) * r / dc, sy + (py - sy) * r / dc
        return qx, qy, dc - r
    if kind == "ellipse":
        cx, cy, ca, sa, a, b = _pad_local_frame(pad)
        lx, ly = _world_to_local(px, py, cx, cy, ca, sa)
        if a <= 1e-12 or b <= 1e-12:
            ax, ay = _local_to_world(-a, -b, cx, cy, ca, sa)
            bx, by = _local_to_world(a, b, cx, cy, ca, sa)
            return _closest_point_on_seg(px, py, ax, ay, bx, by)
        x, y = abs(lx), abs(ly)
        if (x * x) / (a * a) + (y * y) / (b * b) <= 1.0:
            return px, py, 0.0
        a2, b2 = a * a, b * b
        ax_e, by_e = a * x, b * y
        lo = 0.0
        hi = max(ax_e, by_e) + max(a2, b2)
        while (ax_e / (a2 + hi)) ** 2 + (by_e / (b2 + hi)) ** 2 > 1.0:
            hi *= 2.0
        for _ in range(80):
            mid = (lo + hi) * 0.5
            if (ax_e / (a2 + mid)) ** 2 + (by_e / (b2 + mid)) ** 2 > 1.0:
                lo = mid
            else:
                hi = mid
            if hi - lo <= 1e-14 * (1.0 + hi):
                break
        t = (lo + hi) * 0.5
        qlx = math.copysign((a2 * x) / (a2 + t), lx)
        qly = math.copysign((b2 * y) / (b2 + t), ly)
        qx, qy = _local_to_world(qlx, qly, cx, cy, ca, sa)
        return qx, qy, math.hypot(px - qx, py - qy)
    cx, cy, ca, sa, hw, hh = _pad_local_frame(pad)
    lx, ly = _world_to_local(px, py, cx, cy, ca, sa)
    qlx = max(-hw, min(hw, lx))
    qly = max(-hh, min(hh, ly))
    qx, qy = _local_to_world(qlx, qly, cx, cy, ca, sa)
    return qx, qy, math.hypot(px - qx, py - qy)


def _closest_points_pad_to_segment(
    pad: dict[str, Any], x1: float, y1: float, x2: float, y2: float
) -> tuple[tuple[float, float], tuple[float, float], float]:
    d = _pad_to_segment_dist(pad, x1, y1, x2, y2)
    if d <= 1e-9:
        return (x1, y1), (x1, y1), 0.0
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        sx, sy, _ = _closest_point_on_seg(float(pad["cx_mm"]), float(pad["cy_mm"]), x1, y1, x2, y2)
        qx, qy, _ = _closest_point_on_pad_to_point(pad, sx, sy)
        return (qx, qy), (sx, sy), d
    if kind == "oval":
        ax, ay, bx, by, r = _pad_stadium_segment(pad)
        pa, pb, sd = _closest_points_between_segments(ax, ay, bx, by, x1, y1, x2, y2)
        if sd <= r:
            return pb, pb, 0.0
        qx = pa[0] + (pb[0] - pa[0]) * r / sd
        qy = pa[1] + (pb[1] - pa[1]) * r / sd
        return (qx, qy), pb, d
    if kind == "rect":
        corners = _pad_corners_mm(pad)
        best_pair: tuple[float, tuple[float, float], tuple[float, float]] | None = None
        for i in range(4):
            p1, p2 = corners[i], corners[(i + 1) % 4]
            pa, pb, cd = _closest_points_between_segments(p1[0], p1[1], p2[0], p2[1], x1, y1, x2, y2)
            if best_pair is None or cd < best_pair[0]:
                best_pair = (cd, pa, pb)
        assert best_pair is not None
        return best_pair[1], best_pair[2], d
    # Ellipse: check endpoints and exact support point facing the line.
    q1x, q1y, d1 = _closest_point_on_pad_to_point(pad, x1, y1)
    q2x, q2y, d2 = _closest_point_on_pad_to_point(pad, x2, y2)
    best_p, best_s, best_d = ((q1x, q1y), (x1, y1), d1) if d1 <= d2 else ((q2x, q2y), (x2, y2), d2)
    cx, cy, ca, sa, a, b = _pad_local_frame(pad)
    if a > 1e-12 and b > 1e-12:
        lx1, ly1 = _world_to_local(x1, y1, cx, cy, ca, sa)
        lx2, ly2 = _world_to_local(x2, y2, cx, cy, ca, sa)
        dx, dy = lx2 - lx1, ly2 - ly1
        seg_len = math.hypot(dx, dy)
        if seg_len > 1e-12:
            nx, ny = -dy / seg_len, dx / seg_len
            if nx * lx1 + ny * ly1 < 0.0:
                nx, ny = -nx, -ny
            supp = math.hypot(a * nx, b * ny)
            qlx, qly = (a * a * nx) / supp, (b * b * ny) / supp
            qx, qy = _local_to_world(qlx, qly, cx, cy, ca, sa)
            sx, sy, sd = _closest_point_on_seg(qx, qy, x1, y1, x2, y2)
            if sd < best_d:
                best_p, best_s, best_d = (qx, qy), (sx, sy), sd
    return best_p, best_s, d


def _bridge_crosses_outline_or_outside(
    p1: tuple[float, float],
    p2: tuple[float, float],
    closed_segs: list[tuple[float, float, float, float]],
) -> bool:
    """Return True if the straight bridge from `p1` to `p2` crosses/touches `closed_segs` or leaves the board."""
    x1, y1 = p1
    x2, y2 = p2
    if math.hypot(x2 - x1, y2 - y1) <= 1e-9:
        return not _point_in_segments_even_odd(x1, y1, closed_segs)
    for seg in closed_segs:
        if _segment_to_segment_dist(x1, y1, x2, y2, *seg) <= EPS:
            return True
    mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
    return not _point_in_segments_even_odd(mx, my, closed_segs)


def _check_dfm_01_edge_clearance(
    outline_info: dict[str, Any],
    pads: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    tracks_by_net: dict[str, list[dict[str, Any]]] | None = None,
    unverified_arcs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    all_segs = outline_info["all_segments"]
    closed_segs = outline_info["closed_segments"]

    if not all_segs:
        findings.append(
            {
                "code": "EDGE_CLEARANCE_NO_OUTLINE",
                "severity": "fail",
                "message": "缺少板框轮廓，无法计算焊盘/过孔/走线距板边安全距",
                "evidence": None,
            }
        )
        return {
            "rule_id": "DFM-01",
            "code": "EDGE_CLEARANCE",
            "title": "板边安全距与器件越界",
            "status": "FAIL",
            "dynamic_uncovered_checks": [],
            "unverified_track_edge_count": 0,
            "checked_tracks": 0,
            "findings": findings,
        }

    # Only run point-in-polygon when the outline contains at least one closed loop.
    can_test_inside = len(closed_segs) > 0
    can_test_track_inside = bool(outline_info.get("is_closed")) and len(closed_segs) > 0
    outline_verts: set[tuple[float, float]] = set()
    for x1, y1, x2, y2 in all_segs:
        outline_verts.add((x1, y1))
        outline_verts.add((x2, y2))
    min_clearance_mm: float | None = None
    fail_count = 0
    warn_count = 0
    dynamic_uncovered: list[str] = []
    unverified_track_edge_count = 0
    checked_tracks = 0

    def record_issue(
        target: str,
        scope_kind: str,
        dist_mm: float,
        outside: bool,
        cx: float,
        cy: float,
        *,
        cuts_copper: bool = False,
        approx_conservative: bool = False,
    ) -> None:
        nonlocal fail_count, warn_count, min_clearance_mm
        eff = -abs(dist_mm) if (outside and not cuts_copper) else (0.0 if cuts_copper else dist_mm)
        if min_clearance_mm is None or eff < min_clearance_mm:
            min_clearance_mm = eff
        if cuts_copper:
            fail_count += 1
            findings.append(
                {
                    "code": "OUTLINE_CUTS_COPPER",
                    "severity": "fail",
                    "target": target,
                    "message": f"{scope_kind} {target} 内部落入板框/内槽轮廓顶点（存在铣穿铜/割破焊盘风险，中心 ({cx:.2f}, {cy:.2f}) mm）",
                    "evidence": {"target": target, "cx_mm": round(cx, 3), "cy_mm": round(cy, 3), "distance_mm": 0.0},
                }
            )
        elif outside:
            fail_count += 1
            findings.append(
                {
                    "code": "OUT_OF_BOARD",
                    "severity": "fail",
                    "target": target,
                    "message": f"{scope_kind} {target} 越出板框外部（中心 ({cx:.2f}, {cy:.2f}) mm）",
                    "evidence": {"target": target, "cx_mm": round(cx, 3), "cy_mm": round(cy, 3), "distance_mm": round(eff, 3)},
                }
            )
        elif dist_mm < EDGE_FAIL_MM - EPS:
            if approx_conservative:
                warn_count += 1
                findings.append(
                    {
                        "code": "EDGE_CLEARANCE_APPROX_REVIEW",
                        "severity": "warn",
                        "target": target,
                        "message": (
                            f"{scope_kind} {target} 近似外包框距板边 {dist_mm:.3f} mm（低于 {EDGE_FAIL_MM:.2f} mm 红线），"
                            "因封装图形采用保守近似外包框，请人工复核实际铜边安全距"
                        ),
                        "evidence": {
                            "target": target,
                            "distance_mm": round(dist_mm, 3),
                            "min_required_mm": EDGE_FAIL_MM,
                            "geometry_approx": "rotated_rect_bbox_conservative",
                        },
                    }
                )
            else:
                fail_count += 1
                findings.append(
                    {
                        "code": "EDGE_CLEARANCE_LT_0_30MM",
                        "severity": "fail",
                        "target": target,
                        "message": f"{scope_kind} {target} 距板边仅 {dist_mm:.3f} mm（低于 {EDGE_FAIL_MM:.2f} mm 红线），存在铣边割铜/露铜风险",
                        "evidence": {"target": target, "distance_mm": round(dist_mm, 3), "min_required_mm": EDGE_FAIL_MM},
                    }
                )
        elif dist_mm < EDGE_WARN_MM - EPS:
            warn_count += 1
            findings.append(
                {
                    "code": "EDGE_CLEARANCE_LT_0_50MM",
                    "severity": "warn",
                    "target": target,
                    "message": f"{scope_kind} {target} 距板边 {dist_mm:.3f} mm（处于 {EDGE_FAIL_MM:.2f}–{EDGE_WARN_MM:.2f} mm 警戒区），V-Cut 拼板受力易损，建议留足 ≥ {EDGE_WARN_MM:.2f} mm",
                    "evidence": {"target": target, "distance_mm": round(dist_mm, 3), "recommended_mm": EDGE_WARN_MM},
                }
            )

    for pad in pads:
        cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
        target = pad["pin_id"]
        kind = _pad_shape_kind(pad)
        approx_conservative = pad.get("geometry_approx") == "rotated_rect_bbox_conservative"
        outside = False
        cuts_copper = False

        if can_test_inside and not _point_in_segments_even_odd(cx, cy, closed_segs):
            outside = True

        # Detect internal cutout/slot vertices that fall completely inside a pad (edge distance alone misses this).
        if not approx_conservative and any(_point_in_pad(vx, vy, pad, tol=EPS) for vx, vy in outline_verts):
            cuts_copper = True
            outside = True
            edge_d = 0.0
        elif kind == "rect":
            corners = _pad_corners_mm(pad)
            if can_test_inside and not outside:
                if any(not _point_in_segments_even_odd(kx, ky, closed_segs) for kx, ky in corners):
                    outside = True
            edge_d = min((_pad_to_segment_dist(pad, *seg) for seg in all_segs), default=0.0)
        else:
            # Exact distance for circle, stadium (oval, incl. EasyEDA w!=h ELLIPSE), and direct-call ellipse pads.
            # Because each shape is convex and connected, if its center is inside the board
            # then any protrusion crosses an outline segment (edge_d == 0).
            edge_d = min((_pad_to_segment_dist(pad, *seg) for seg in all_segs), default=0.0)
            if edge_d <= EPS:
                outside = True
                if kind == "circle":
                    center_d = min((_point_to_segment_dist(cx, cy, *seg) for seg in all_segs), default=0.0)
                    edge_d = center_d - float(pad["radius_mm"])
        record_issue(
            target,
            "焊盘",
            edge_d,
            outside,
            cx,
            cy,
            cuts_copper=cuts_copper,
            approx_conservative=approx_conservative,
        )

    for via in vias:
        cx, cy = float(via["cx_mm"]), float(via["cy_mm"])
        r = float(via.get("outer_diameter_mm") or 0.0) / 2.0
        target = f"VIA:{via.get('id', '?')}"
        cuts_copper = r > 0.0 and any(math.hypot(vx - cx, vy - cy) <= r + EPS for vx, vy in outline_verts)
        center_d = min((_point_to_segment_dist(cx, cy, *seg) for seg in all_segs), default=0.0)
        outside = cuts_copper or (can_test_inside and not _point_in_segments_even_odd(cx, cy, closed_segs))
        edge_d = 0.0 if cuts_copper else (center_d - r)
        if edge_d < 0:
            outside = True
        record_issue(target, "过孔", edge_d, outside, cx, cy, cuts_copper=cuts_copper)

    # Track solid-width edge clearance & containment check (lines + arcs, incl. empty net "").
    unverified_arc_map: dict[tuple[str, str], dict[str, Any]] = {}
    for ua in unverified_arcs or []:
        if not isinstance(ua, dict):
            continue
        aid = str(ua.get("parent_id") or ua.get("id") or "?")
        anet = str(ua.get("net") or "").strip()
        key = (anet, aid)
        if key not in unverified_arc_map:
            entry: dict[str, Any] = {
                "id": aid,
                "net": anet,
                "layer_id": int(ua.get("layer_id") or 0),
                "reason": str(ua.get("reason") or "unverified_arc"),
            }
            if ua.get("chord_error_mm") is not None:
                entry["chord_error_mm"] = float(ua["chord_error_mm"])
            unverified_arc_map[key] = entry

    track_findings_by_parent: dict[tuple[int, str, str], dict[str, Any]] = {}
    for net, segs in (tracks_by_net or {}).items():
        net_s = str(net or "").strip()
        for idx, t in enumerate(segs):
            if not all(_is_finite_num(t.get(k)) for k in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")):
                continue
            checked_tracks += 1
            lid = int(t.get("layer_id") or 0)
            x1, y1 = float(t["x1_mm"]), float(t["y1_mm"])
            x2, y2 = float(t["x2_mm"]), float(t["y2_mm"])
            width_mm = max(0.0, float(t.get("width_mm") or 0.0)) if _is_finite_num(t.get("width_mm")) else 0.0
            hw = width_mm * 0.5
            tid = str(t.get("id") or f"{net_s or 'NO_NET'}:L{lid}:T{idx}")
            parent_id = str(t.get("parent_id") or _SEG_SUFFIX_RE.sub("", tid))
            kind = "arc" if str(t.get("kind") or "").lower() == "arc" else "line"
            sag = max(0.0, float(t.get("chord_error_mm") or 0.0)) if _is_finite_num(t.get("chord_error_mm")) else 0.0
            arc_spec = _parse_arc_spec(t.get("arc_spec")) if kind == "arc" else None

            if kind == "arc":
                if _is_track_arc_unverified(t, sag) or (arc_spec is None and sag > 0.0):
                    ukey = (net_s, parent_id)
                    if ukey not in unverified_arc_map:
                        unverified_arc_map[ukey] = {
                            "id": parent_id,
                            "net": net_s,
                            "layer_id": lid,
                            "reason": (
                                "arc_chord_error_exceeds_limit"
                                if _is_track_arc_unverified(t, sag)
                                else "arc_missing_exact_spec"
                            ),
                            "chord_error_mm": round(sag, 6),
                        }

            if arc_spec is not None:
                center_d = min(
                    (_segment_to_arc_dist(sx1, sy1, sx2, sy2, arc_spec) for sx1, sy1, sx2, sy2 in all_segs),
                    default=0.0,
                )
                cx_a, cy_a, r_a, a0_a, sw_a = arc_spec
                mid_ang = a0_a + sw_a * 0.5
                mid_x = cx_a + r_a * math.cos(mid_ang)
                mid_y = cy_a + r_a * math.sin(mid_ang)
                eff_center_d = center_d
            else:
                center_d = min(
                    (_segment_to_segment_dist(x1, y1, x2, y2, *seg) for seg in all_segs),
                    default=0.0,
                )
                mid_x = (x1 + x2) * 0.5
                mid_y = (y1 + y2) * 0.5
                eff_center_d = max(0.0, center_d - sag) if (kind == "arc" and sag > 0.0) else center_d

            edge_d = eff_center_d - hw
            outside_pts: list[tuple[float, float]] = []
            if can_test_track_inside:
                for px, py in ((x1, y1), (x2, y2), (mid_x, mid_y)):
                    if not _point_in_segments_even_odd(px, py, closed_segs):
                        outside_pts.append((px, py))

            pt_outside = bool(outside_pts)
            if pt_outside:
                max_out_pt_d = max(
                    min((_point_to_segment_dist(px, py, *seg) for seg in all_segs), default=0.0)
                    for px, py in outside_pts
                )
                out_depth = max_out_pt_d + hw
                signed_dist = -out_depth
                out_of_board_mm = out_depth
                status_rank = 0
                code = "TRACK_OUT_OF_BOARD"
                reason = "outside_board_outline"
            elif center_d <= EPS or eff_center_d <= EPS:
                signed_dist = 0.0
                out_of_board_mm = hw
                status_rank = 0
                code = "TRACK_CUTS_OUTLINE"
                reason = "crosses_outline_or_cutout"
            elif edge_d <= EPS:
                signed_dist = edge_d
                out_of_board_mm = max(0.0, -edge_d)
                status_rank = 0
                code = "TRACK_CUTS_OUTLINE"
                reason = "half_width_exceeds_outline"
            elif edge_d < EDGE_FAIL_MM - EPS:
                signed_dist = edge_d
                out_of_board_mm = 0.0
                status_rank = 1
                code = "TRACK_EDGE_CLEARANCE_LT_0_30MM"
                reason = "below_edge_clearance_fail_threshold"
            elif edge_d < EDGE_WARN_MM - EPS:
                signed_dist = edge_d
                out_of_board_mm = 0.0
                status_rank = 2
                code = "TRACK_EDGE_CLEARANCE_LT_0_50MM"
                reason = "below_edge_clearance_warn_threshold"
            else:
                if min_clearance_mm is None or edge_d < min_clearance_mm:
                    min_clearance_mm = edge_d
                continue

            if min_clearance_mm is None or signed_dist < min_clearance_mm:
                min_clearance_mm = signed_dist

            coords_mm: dict[str, Any] = {
                "x1_mm": round(x1, 5),
                "y1_mm": round(y1, 5),
                "x2_mm": round(x2, 5),
                "y2_mm": round(y2, 5),
            }
            if arc_spec is not None:
                coords_mm["arc_mid_mm"] = [round(mid_x, 5), round(mid_y, 5)]

            rec = {
                "status_rank": status_rank,
                "signed_dist": signed_dist,
                "out_of_board_mm": out_of_board_mm,
                "code": code,
                "severity": "fail" if status_rank <= 1 else "warn",
                "reason": reason,
                "kind": kind,
                "net": net_s,
                "layer_id": lid,
                "parent_id": parent_id,
                "segment_id": tid,
                "coords_mm": coords_mm,
                "width_mm": width_mm,
                "half_width_mm": hw,
                "segment_hit_count": 1,
            }
            pkey = (lid, net_s, parent_id)
            prev = track_findings_by_parent.get(pkey)
            if prev is None:
                track_findings_by_parent[pkey] = rec
            else:
                hits = prev["segment_hit_count"] + 1
                if (rec["status_rank"], rec["signed_dist"], rec["segment_id"]) < (
                    prev["status_rank"],
                    prev["signed_dist"],
                    prev["segment_id"],
                ):
                    rec["segment_hit_count"] = hits
                    track_findings_by_parent[pkey] = rec
                else:
                    prev["segment_hit_count"] = hits

    for (_lid, _net_s, _pid), rec in sorted(
        track_findings_by_parent.items(),
        key=lambda kv: (kv[1]["status_rank"], kv[1]["signed_dist"], kv[0][0], kv[0][1], kv[0][2]),
    ):
        net_label = rec["net"] or "无网络"
        target = f"{rec['net']}:{rec['parent_id']}" if rec["net"] else rec["parent_id"]
        c = rec["coords_mm"]
        hits = rec["segment_hit_count"]
        hit_note = f"（已按母图元归并 {hits} 段）" if hits > 1 else ""
        ev_common: dict[str, Any] = {
            "kind": rec["kind"],
            "net": rec["net"],
            "layer_id": rec["layer_id"],
            "primitive_id": rec["parent_id"],
            "segment_id": rec["segment_id"],
            "coords_mm": c,
            "width_mm": round(rec["width_mm"], 5),
            "half_width_mm": round(rec["half_width_mm"], 5),
            "distance_mm": round(rec["signed_dist"], 3),
            "reason": rec["reason"],
            "segment_hit_count": hits,
        }
        code = rec["code"]
        if code == "TRACK_OUT_OF_BOARD":
            fail_count += 1
            ev_common["out_of_board_mm"] = round(rec["out_of_board_mm"], 3)
            msg = (
                f"层 L{rec['layer_id']} 走线 {rec['parent_id']}（网络 {net_label}，线宽 {rec['width_mm']:.3f} mm）"
                f"越出板框/内槽外部（({c['x1_mm']:.2f}, {c['y1_mm']:.2f}) → ({c['x2_mm']:.2f}, {c['y2_mm']:.2f}) mm，"
                f"越界深度 {rec['out_of_board_mm']:.3f} mm）{hit_note}"
            )
        elif code == "TRACK_CUTS_OUTLINE":
            fail_count += 1
            ev_common["out_of_board_mm"] = round(rec["out_of_board_mm"], 3)
            reason_cn = "穿出凹框或穿过内槽" if rec["reason"] == "crosses_outline_or_cutout" else "实体半宽侵出板边/内槽"
            msg = (
                f"层 L{rec['layer_id']} 走线 {rec['parent_id']}（网络 {net_label}，线宽 {rec['width_mm']:.3f} mm）"
                f"{reason_cn}（({c['x1_mm']:.2f}, {c['y1_mm']:.2f}) → ({c['x2_mm']:.2f}, {c['y2_mm']:.2f}) mm，"
                f"铜边越出/穿边 {rec['out_of_board_mm']:.3f} mm）{hit_note}"
            )
        elif code == "TRACK_EDGE_CLEARANCE_LT_0_30MM":
            fail_count += 1
            ev_common["min_required_mm"] = EDGE_FAIL_MM
            msg = (
                f"层 L{rec['layer_id']} 走线 {rec['parent_id']}（网络 {net_label}，线宽 {rec['width_mm']:.3f} mm）"
                f"铜边距板边仅 {rec['signed_dist']:.3f} mm（低于 {EDGE_FAIL_MM:.2f} mm 红线；"
                f"({c['x1_mm']:.2f}, {c['y1_mm']:.2f}) → ({c['x2_mm']:.2f}, {c['y2_mm']:.2f}) mm）{hit_note}"
            )
        else:
            warn_count += 1
            ev_common["recommended_mm"] = EDGE_WARN_MM
            msg = (
                f"层 L{rec['layer_id']} 走线 {rec['parent_id']}（网络 {net_label}，线宽 {rec['width_mm']:.3f} mm）"
                f"铜边距板边 {rec['signed_dist']:.3f} mm（处于 {EDGE_FAIL_MM:.2f}–{EDGE_WARN_MM:.2f} mm 警戒区；"
                f"({c['x1_mm']:.2f}, {c['y1_mm']:.2f}) → ({c['x2_mm']:.2f}, {c['y2_mm']:.2f}) mm），"
                f"建议留足 ≥ {EDGE_WARN_MM:.2f} mm{hit_note}"
            )
        findings.append(
            {
                "code": code,
                "severity": rec["severity"],
                "target": target,
                "message": msg,
                "evidence": ev_common,
            }
        )

    if checked_tracks > 0 and not outline_info.get("is_closed"):
        dynamic_uncovered.append("track_edge_containment_unverified_open_outline")
        unverified_track_edge_count += checked_tracks
        warn_count += 1
        findings.append(
            {
                "code": "DFM01_OPEN_OUTLINE_TRACK_CONTAINMENT_UNVERIFIED",
                "severity": "warn",
                "target": "Layer11",
                "message": (
                    f"板框未闭合/退化/自交，已计算 {checked_tracks} 段走线的边界距离，"
                    "但无法执行可靠的板内/板外包含判定（已写入 uncovered_checks）"
                ),
                "evidence": {
                    "checked_tracks": checked_tracks,
                    "is_closed": False,
                    "requires_native_drc": True,
                },
            }
        )

    unverified_arc_entries = sorted(unverified_arc_map.values(), key=lambda x: (x["layer_id"], x["net"], x["id"]))
    if unverified_arc_entries:
        arc_ids = [a["id"] for a in unverified_arc_entries]
        dynamic_uncovered.append("unverified_arc_track_edge_clearance")
        unverified_track_edge_count += len(unverified_arc_entries)
        warn_count += 1
        findings.append(
            {
                "code": "DFM01_UNVERIFIED_ARCS",
                "severity": "warn",
                "target": "unverified_arcs",
                "message": (
                    f"存在 {len(unverified_arc_entries)} 条无法精确验证板边安全距的圆弧走线"
                    f"（{', '.join(arc_ids[:8])}），已写入 uncovered_checks，必须执行嘉立创 EDA 原生 DRC 复核"
                ),
                "evidence": {
                    "unverified_arc_count": len(unverified_arc_entries),
                    "arcs": unverified_arc_entries[:20],
                    "requires_native_drc": True,
                },
            }
        )

    status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"
    if status == "PASS":
        obj_summary = (
            f"全部 {len(pads)} 个焊盘、{len(vias)} 个过孔与 {checked_tracks} 段走线均位于板框内，"
            if checked_tracks > 0
            else f"全部 {len(pads)} 个焊盘与 {len(vias)} 个过孔均位于板框内，"
        )
        findings.append(
            {
                "code": "EDGE_CLEARANCE_OK",
                "severity": "info",
                "message": (
                    obj_summary
                    + (f"最小板边铜距 {min_clearance_mm:.3f} mm（≥ {EDGE_WARN_MM:.2f} mm）" if min_clearance_mm is not None else "无可检查对象")
                ),
                "evidence": {"min_clearance_mm": round(min_clearance_mm, 3) if min_clearance_mm is not None else None},
            }
        )

    return {
        "rule_id": "DFM-01",
        "code": "EDGE_CLEARANCE",
        "title": "板边安全距与器件越界",
        "status": status,
        "min_clearance_mm": round(min_clearance_mm, 3) if min_clearance_mm is not None else None,
        "checked_tracks": checked_tracks,
        "unverified_track_edge_count": unverified_track_edge_count,
        "unverified_arc_count": len(unverified_arc_entries),
        "dynamic_uncovered_checks": dynamic_uncovered,
        "findings": findings,
    }


def _ipc2221_ampacity_a(width_mil: float, thickness_mil: float, delta_t_c: float, is_outer: bool) -> float:
    k = 0.048 if is_outer else 0.024
    area_sq_mil = max(0.0, width_mil * thickness_mil)
    return k * (delta_t_c ** 0.44) * (area_sq_mil ** 0.725)


def _check_dfm_03_power_ampacity(
    tracks_by_net: dict[str, list[dict[str, Any]]],
    order_config: dict[str, Any],
    pours_by_net: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    net_reports: list[dict[str, Any]] = []
    fail_count = 0
    warn_count = 0
    pours_map = pours_by_net or {}

    def parse_positive_oz(field: str, default: float) -> float | None:
        nonlocal fail_count
        if field not in order_config or order_config[field] is None:
            return default
        raw = order_config[field]
        if not _is_finite_num(raw) or float(raw) <= 0.0:
            fail_count += 1
            findings.append(
                {
                    "code": "INVALID_COPPER_THICKNESS",
                    "severity": "fail",
                    "target": field,
                    "message": f"铜厚参数 {field}={raw!r} 非法（必须为有限正值 oz），无法核算载流",
                    "evidence": {"field": field, "value": repr(raw)},
                }
            )
            return None
        return float(raw)

    outer_oz = parse_positive_oz("outer_copper_oz", 1.0)
    inner_oz = parse_positive_oz("inner_copper_oz", 0.5)

    rail_currents: dict[str, float] = {}
    raw_rails = order_config.get("rail_currents_a")
    if isinstance(raw_rails, dict):
        for k, v in raw_rails.items():
            if v is None:
                continue
            rname = str(k).strip()
            if not rname or not _is_finite_num(v) or float(v) <= 0.0:
                fail_count += 1
                findings.append(
                    {
                        "code": "INVALID_RAIL_CURRENT",
                        "severity": "fail",
                        "target": rname or str(k),
                        "message": f"声明电流参数 rail_currents_a[{k!r}]={v!r} 非法（必须为有限正值 A），禁止静默放行",
                        "evidence": {"rail": rname or str(k), "value": repr(v)},
                    }
                )
                continue
            rail_currents[rname] = float(v)

    if outer_oz is None or inner_oz is None:
        return (
            {
                "rule_id": "DFM-03",
                "code": "POWER_TRACE_AMPACITY",
                "title": "电源线宽与 IPC-2221 载流核算",
                "status": "FAIL",
                "power_nets": net_reports,
                "findings": findings,
            },
            net_reports,
        )

    outer_mil = outer_oz * 1.37
    inner_mil = inner_oz * 1.37
    rail_currents_upper = {k.upper(): (k, v) for k, v in rail_currents.items()}
    matched_declared_keys: set[str] = set()
    pours_upper = {k.upper() for k in pours_map if k}

    for net in sorted(tracks_by_net):
        if not net:
            continue
        exact_hit = net in rail_currents
        upper_hit = net.upper() in rail_currents_upper
        is_declared = exact_hit or upper_hit
        if not is_declared and not POWER_NET_RE.match(net):
            continue
        declared_key = net if exact_hit else (rail_currents_upper[net.upper()][0] if upper_hit else None)
        target_a = rail_currents[net] if exact_hit else (rail_currents_upper[net.upper()][1] if upper_hit else None)
        if declared_key is not None:
            matched_declared_keys.add(declared_key)

        segs = [s for s in tracks_by_net[net] if _is_finite_num(s.get("width_mil")) and float(s["width_mil"]) > 0.0]
        if not segs:
            if is_declared:
                fail_count += 1
                findings.append(
                    {
                        "code": "POWER_RAIL_NO_VALID_WIDTH",
                        "severity": "fail",
                        "target": net,
                        "message": f"声明电源轨 {net}（目标 {target_a:.2f} A）存在走线记录但无有效正线宽，无法核算载流",
                        "evidence": {"net": net, "declared_current_a": target_a},
                    }
                )
            continue

        # Track BOTH the lowest-ampacity segment (handles mixed outer/inner layers)
        # AND the physically narrowest-width segment independently.
        worst_seg = None
        worst_i20 = float("inf")
        worst_i10 = 0.0
        narrow_seg = None
        narrow_w_mil = float("inf")
        narrow_i20 = float("inf")
        narrow_i10 = 0.0
        for s in segs:
            is_outer = int(s["layer_id"]) in (1, 2)
            t_mil = outer_mil if is_outer else inner_mil
            w_mil = float(s["width_mil"])
            i10 = _ipc2221_ampacity_a(w_mil, t_mil, 10.0, is_outer)
            i20 = _ipc2221_ampacity_a(w_mil, t_mil, 20.0, is_outer)
            if i20 < worst_i20:
                worst_i20 = i20
                worst_i10 = i10
                worst_seg = (s, is_outer, t_mil, w_mil)
            if w_mil < narrow_w_mil - 1e-9 or (abs(w_mil - narrow_w_mil) <= 1e-9 and i20 < narrow_i20):
                narrow_w_mil = w_mil
                narrow_i20 = i20
                narrow_i10 = i10
                narrow_seg = (s, is_outer, t_mil, w_mil)

        assert worst_seg is not None and narrow_seg is not None
        ws, w_is_outer, w_t_mil, w_w_mil = worst_seg
        ns, n_is_outer, n_t_mil, n_w_mil = narrow_seg
        margin_dt10 = round(worst_i10 - target_a, 3) if target_a is not None else None
        margin_dt20 = round(worst_i20 - target_a, 3) if target_a is not None else None
        report = {
            "net": net,
            "layer_id": ws["layer_id"],
            "layer_zone": "outer" if w_is_outer else "inner",
            "copper_thickness_mil": round(w_t_mil, 3),
            "lowest_ampacity_width_mil": round(w_w_mil, 3),
            "min_width_mil": round(n_w_mil, 3),
            "min_width_layer_id": ns["layer_id"],
            "min_width_layer_zone": "outer" if n_is_outer else "inner",
            "min_width_max_current_dt10_a": round(narrow_i10, 3),
            "min_width_max_current_dt20_a": round(narrow_i20, 3),
            "min_width_coord_mm": [round(ns["x1_mm"], 2), round(ns["y1_mm"], 2), round(ns["x2_mm"], 2), round(ns["y2_mm"], 2)],
            "max_current_dt10_a": round(worst_i10, 3),
            "max_current_dt20_a": round(worst_i20, 3),
            "margin_dt10_a": margin_dt10,
            "margin_dt20_a": margin_dt20,
            "declared_current_a": target_a,
            "coord_mm": [round(ws["x1_mm"], 2), round(ws["y1_mm"], 2), round(ws["x2_mm"], 2), round(ws["y2_mm"], 2)],
        }
        net_reports.append(report)

        if target_a is not None and target_a > worst_i20 + EPS:
            fail_count += 1
            findings.append(
                {
                    "code": "POWER_TRACE_OVERCURRENT",
                    "severity": "fail",
                    "target": net,
                    "message": (
                        f"电源网络 {net} 最低载流段仅 {w_w_mil:.2f} mil（{'外层' if w_is_outer else '内层'} {w_t_mil:.3f} mil），"
                        f"IPC-2221 ΔT=10°C 上限 {worst_i10:.2f} A（余量 {margin_dt10:+.2f} A）/"
                        f" ΔT=20°C 上限 {worst_i20:.2f} A（余量 {margin_dt20:+.2f} A），"
                        f"低于声明目标电流 {target_a:.2f} A"
                        f"（最低载流段坐标 ({ws['x1_mm']:.2f}, {ws['y1_mm']:.2f}) → ({ws['x2_mm']:.2f}, {ws['y2_mm']:.2f}) mm；"
                        f"最窄线宽段 {n_w_mil:.2f} mil，坐标 ({ns['x1_mm']:.2f}, {ns['y1_mm']:.2f}) → ({ns['x2_mm']:.2f}, {ns['y2_mm']:.2f}) mm）"
                    ),
                    "evidence": report,
                }
            )
        elif target_a is not None and target_a > worst_i10 + EPS:
            warn_count += 1
            findings.append(
                {
                    "code": "POWER_TRACE_DT10_MARGIN_WARN",
                    "severity": "warn",
                    "target": net,
                    "message": (
                        f"电源网络 {net} 声明电流 {target_a:.2f} A 高于 ΔT=10°C 载流上限 {worst_i10:.2f} A（余量 {margin_dt10:+.2f} A），"
                        f"但低于 ΔT=20°C 上限 {worst_i20:.2f} A（余量 {margin_dt20:+.2f} A），请注意温升"
                        f"（最低载流段 {w_w_mil:.2f} mil {'外层' if w_is_outer else '内层'}）"
                    ),
                    "evidence": report,
                }
            )

        # Independently check narrowest width so e.g. outer 7 mil + inner 12 mil still warns on 7 mil.
        if n_w_mil < POWER_WARN_MIN_MIL - EPS:
            warn_count += 1
            margin_note = (
                f"；声明 {target_a:.2f} A，最低载流段余量 ΔT=10°C {margin_dt10:+.2f} A / ΔT=20°C {margin_dt20:+.2f} A"
                if target_a is not None
                else ""
            )
            findings.append(
                {
                    "code": "POWER_TRACE_NARROW_LT_10MIL",
                    "severity": "warn",
                    "target": net,
                    "message": (
                        f"电源网络 {net} 最窄处 {n_w_mil:.2f} mil（{'外层' if n_is_outer else '内层'}）< {POWER_WARN_MIN_MIL:.0f} mil，"
                        f"估算该段安全载流：ΔT=10°C 约 {narrow_i10:.2f} A / ΔT=20°C 约 {narrow_i20:.2f} A"
                        f"{margin_note}"
                        f"（坐标 ({ns['x1_mm']:.2f}, {ns['y1_mm']:.2f}) → ({ns['x2_mm']:.2f}, {ns['y2_mm']:.2f}) mm）"
                    ),
                    "evidence": report,
                }
            )

    # Check declared rails that were NOT matched by any track net.
    for rail_name, target_a in sorted(rail_currents.items()):
        if rail_name in matched_declared_keys:
            continue
        if rail_name in pours_map or rail_name.upper() in pours_upper:
            fail_count += 1
            findings.append(
                {
                    "code": "POWER_RAIL_POUR_ONLY_UNVERIFIED",
                    "severity": "fail",
                    "target": rail_name,
                    "message": (
                        f"声明电源轨 {rail_name}（目标 {target_a:.2f} A）仅检测到铺铜而无独立走线，"
                        "无法自动核算载流颈缩截面（禁止静默放行）"
                    ),
                    "evidence": {"net": rail_name, "declared_current_a": target_a},
                }
            )
        else:
            fail_count += 1
            findings.append(
                {
                    "code": "POWER_RAIL_NOT_FOUND",
                    "severity": "fail",
                    "target": rail_name,
                    "message": (
                        f"声明电源轨 {rail_name}（目标 {target_a:.2f} A）未匹配到任何走线或铺铜，"
                        "无法完成载流核算（禁止静默放行）"
                    ),
                    "evidence": {"net": rail_name, "declared_current_a": target_a},
                }
            )

    status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"
    if status == "PASS":
        margin_parts = [
            f"{r['net']}: ΔT=10°C {r['margin_dt10_a']:+.2f}A / ΔT=20°C {r['margin_dt20_a']:+.2f}A"
            for r in net_reports
            if r["declared_current_a"] is not None
        ]
        msg = (
            f"共核查 {len(net_reports)} 条电源走线网络，最窄线宽均 ≥ {POWER_WARN_MIN_MIL:.0f} mil 且满足声明载流"
            + (f"（余量：{'; '.join(margin_parts)}）" if margin_parts else "")
            if net_reports
            else "未检测到独立电源铜走线（可能全部由铺铜承载或无电源网）"
        )
        findings.append(
            {
                "code": "POWER_TRACE_AMPACITY_OK",
                "severity": "info",
                "message": msg,
                "evidence": {"checked_power_nets": len(net_reports)},
            }
        )

    return (
        {
            "rule_id": "DFM-03",
            "code": "POWER_TRACE_AMPACITY",
            "title": "电源线宽与 IPC-2221 载流核算",
            "status": status,
            "power_nets": net_reports,
            "findings": findings,
        },
        net_reports,
    )


# Floating-point / mil-to-mm rounding tolerance (1 um = 0.039 mil) kept strictly separate from
# physical copper half-widths/radii so electrical gaps (even 1 mil = 0.0254 mm) are never bridged.
GEOM_TOUCH_TOL_MM = 0.001


def _layers_compatible(l1: int, l2: int) -> bool:
    return l1 == 12 or l2 == 12 or l1 == l2


def _point_in_polygon_or_on_edge(
    px: float, py: float, poly: list[tuple[float, float]], tol: float = 1e-6
) -> bool:
    """Return True if (px, py) lies inside `poly` or within `tol` mm of its boundary."""
    n = len(poly)
    if n < 3:
        return False
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if _point_to_segment_dist(px, py, x1, y1, x2, y2) <= tol:
            return True
    segs = [(poly[i][0], poly[i][1], poly[(i + 1) % n][0], poly[(i + 1) % n][1]) for i in range(n)]
    return _point_in_segments_even_odd(px, py, segs)


def _segment_touches_polygon(
    x1: float, y1: float, x2: float, y2: float, poly: list[tuple[float, float]], tol: float = 0.05
) -> bool:
    if _point_in_polygon_or_on_edge(x1, y1, poly, tol=tol) or _point_in_polygon_or_on_edge(x2, y2, poly, tol=tol):
        return True
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        if _segment_to_segment_dist(x1, y1, x2, y2, ax, ay, bx, by) <= tol:
            return True
    return False


def _pad_touches_polygon(pad: dict[str, Any], poly: list[tuple[float, float]], tol: float = GEOM_TOUCH_TOL_MM) -> bool:
    # Never treat unverified bounding-box approximations as real copper contact.
    if pad.get("geometry_approx") == "rotated_rect_bbox_conservative":
        return False
    cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
    if _point_in_polygon_or_on_edge(cx, cy, poly, tol=tol):
        return True
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        return _point_in_polygon_or_on_edge(cx, cy, poly, tol=float(pad["radius_mm"]) + tol)
    if any(_point_in_pad(vx, vy, pad, tol=tol) for vx, vy in poly):
        return True
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        if _pad_to_segment_dist(pad, ax, ay, bx, by) <= tol:
            return True
    return False


def _poly_bbox(poly: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return min(xs), min(ys), max(xs), max(ys)


def _aabb_overlaps(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    tol: float = 0.0,
) -> bool:
    return not (a[2] + tol < b[0] or b[2] + tol < a[0] or a[3] + tol < b[1] or b[3] + tol < a[1])


def _compile_ring(poly: list[tuple[float, float]]) -> dict[str, Any]:
    n = len(poly)
    segs = [(poly[i][0], poly[i][1], poly[(i + 1) % n][0], poly[(i + 1) % n][1]) for i in range(n)]
    rbb = _poly_bbox(poly)
    # Optional Y-band index for large curved rings (e.g. 2000+ seg outer board pour rings).
    y_bands: list[list[tuple[float, float, float, float]]] | None = None
    band_min_y = rbb[1]
    band_inv_h = 0.0
    if n > 64 and rbb[3] > rbb[1]:
        n_bands = min(64, max(8, n // 32))
        band_h = (rbb[3] - rbb[1]) / n_bands
        band_inv_h = 1.0 / band_h
        y_bands = [[] for _ in range(n_bands)]
        for seg in segs:
            sy0 = seg[1] if seg[1] <= seg[3] else seg[3]
            sy1 = seg[3] if seg[1] <= seg[3] else seg[1]
            b0 = int((sy0 - band_min_y) * band_inv_h)
            b1 = int((sy1 - band_min_y) * band_inv_h)
            if b0 < 0:
                b0 = 0
            if b1 >= n_bands:
                b1 = n_bands - 1
            for bi in range(b0, b1 + 1):
                y_bands[bi].append(seg)
    return {
        "pts": poly,
        "bbox": rbb,
        "segs": segs,
        "y_bands": y_bands,
        "band_min_y": band_min_y,
        "band_inv_h": band_inv_h,
    }


def _ring_segs_for_y(ring: dict[str, Any], y0: float, y1: float) -> list[tuple[float, float, float, float]]:
    y_bands = ring["y_bands"]
    if y_bands is None:
        return ring["segs"]
    n_bands = len(y_bands)
    inv_h = ring["band_inv_h"]
    min_y = ring["band_min_y"]
    b0 = int((y0 - min_y) * inv_h)
    b1 = int((y1 - min_y) * inv_h)
    if b0 < 0:
        b0 = 0
    if b1 >= n_bands:
        b1 = n_bands - 1
    if b0 == b1:
        return y_bands[b0]
    out: list[tuple[float, float, float, float]] = []
    seen: set[tuple[float, float, float, float]] = set()
    for bi in range(b0, b1 + 1):
        for seg in y_bands[bi]:
            if seg not in seen:
                seen.add(seg)
                out.append(seg)
    return out


def _point_in_compiled_ring(px: float, py: float, ring: dict[str, Any]) -> bool:
    bb = ring["bbox"]
    if not (bb[0] <= px <= bb[2] and bb[1] <= py <= bb[3]):
        return False
    y_bands = ring["y_bands"]
    if y_bands is None:
        segs = ring["segs"]
    else:
        bi = int((py - ring["band_min_y"]) * ring["band_inv_h"])
        if bi < 0:
            bi = 0
        elif bi >= len(y_bands):
            bi = len(y_bands) - 1
        segs = y_bands[bi]
    return _point_in_segments_even_odd(px, py, segs)


def _compile_pour_region(layer_id: int, raw_rings: list[list[tuple[float, float]]]) -> dict[str, Any] | None:
    rings = [_compile_ring(r) for r in raw_rings if len(r) >= 3]
    if not rings:
        return None
    min_x = min(r["bbox"][0] for r in rings)
    min_y = min(r["bbox"][1] for r in rings)
    max_x = max(r["bbox"][2] for r in rings)
    max_y = max(r["bbox"][3] for r in rings)
    return {"layer_id": layer_id, "bbox": (min_x, min_y, max_x, max_y), "rings": rings}


def _compile_pour_components(
    layer_id: int,
    raw_rings: list[list[tuple[float, float]]],
    precomputed_components: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Split a multi-ring pour region into independent solid copper component regions.

    Every even-depth outer ring (0, 2, 4...) together with only its direct depth-(d+1) hole rings
    becomes its own compiled region and Union-Find node (prevents falsely merging disjoint islands
    or unbridged islands-in-holes).
    """
    valid_rings = [r for r in raw_rings if len(r) >= 3]
    if not valid_rings:
        return []
    if len(valid_rings) == 1:
        comp = _compile_pour_region(layer_id, valid_rings)
        return [comp] if comp is not None else []

    comps_spec: list[dict[str, Any]] = []
    if isinstance(precomputed_components, list) and precomputed_components and len(valid_rings) == len(raw_rings):
        ok = True
        for entry in precomputed_components:
            if not isinstance(entry, dict) or not isinstance(entry.get("outer_ring_index"), int):
                ok = False
                break
            oi = entry["outer_ring_index"]
            his = entry.get("hole_ring_indices")
            if not (0 <= oi < len(valid_rings)) or not isinstance(his, list) or not all(
                isinstance(h, int) and 0 <= h < len(valid_rings) for h in his
            ):
                ok = False
                break
            comps_spec.append({"outer_ring_index": oi, "hole_ring_indices": his})
        if not ok:
            comps_spec = []

    if not comps_spec:
        topo = _analyze_region_topology(valid_rings)
        comps_spec = topo["components"]

    compiled_all = [_compile_ring(r) for r in valid_rings]
    out: list[dict[str, Any]] = []
    for entry in comps_spec:
        indices = [entry["outer_ring_index"], *entry["hole_ring_indices"]]
        sub_rings = [compiled_all[idx] for idx in indices]
        min_x = min(r["bbox"][0] for r in sub_rings)
        min_y = min(r["bbox"][1] for r in sub_rings)
        max_x = max(r["bbox"][2] for r in sub_rings)
        max_y = max(r["bbox"][3] for r in sub_rings)
        out.append({"layer_id": layer_id, "bbox": (min_x, min_y, max_x, max_y), "rings": sub_rings})
    return out


def _point_in_region_even_odd(px: float, py: float, region: dict[str, Any]) -> bool:
    """Return True iff `(px, py)` lies strictly inside solid copper under the even-odd fill rule."""
    bb = region["bbox"]
    if not (bb[0] <= px <= bb[2] and bb[1] <= py <= bb[3]):
        return False
    inside = False
    for ring in region["rings"]:
        if _point_in_compiled_ring(px, py, ring):
            inside = not inside
    return inside


def _point_in_region_or_on_edge(
    px: float, py: float, region: dict[str, Any], tol: float = GEOM_TOUCH_TOL_MM
) -> bool:
    bb = region["bbox"]
    if not (bb[0] - tol <= px <= bb[2] + tol and bb[1] - tol <= py <= bb[3] + tol):
        return False
    if _point_in_region_even_odd(px, py, region):
        return True
    for ring in region["rings"]:
        rbb = ring["bbox"]
        if not (rbb[0] - tol <= px <= rbb[2] + tol and rbb[1] - tol <= py <= rbb[3] + tol):
            continue
        for x1, y1, x2, y2 in _ring_segs_for_y(ring, py - tol, py + tol):
            if _point_to_segment_dist(px, py, x1, y1, x2, y2) <= tol:
                return True
    return False


def _segment_touches_region(
    x1: float, y1: float, x2: float, y2: float, region: dict[str, Any], tol: float = GEOM_TOUCH_TOL_MM
) -> bool:
    sbb = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
    if not _aabb_overlaps(sbb, region["bbox"], tol=tol):
        return False
    if _point_in_region_even_odd(x1, y1, region) or _point_in_region_even_odd(x2, y2, region):
        return True
    for ring in region["rings"]:
        if not _aabb_overlaps(sbb, ring["bbox"], tol=tol):
            continue
        for ax, ay, bx, by in _ring_segs_for_y(ring, sbb[1] - tol, sbb[3] + tol):
            if max(ax, bx) + tol < sbb[0] or min(ax, bx) - tol > sbb[2]:
                continue
            if _segment_to_segment_dist(x1, y1, x2, y2, ax, ay, bx, by) <= tol:
                return True
    return False


def _pad_touches_region(pad: dict[str, Any], region: dict[str, Any], tol: float = GEOM_TOUCH_TOL_MM) -> bool:
    # Never treat unverified bounding-box approximations as real copper contact.
    if pad.get("geometry_approx") == "rotated_rect_bbox_conservative":
        return False
    pbb = _pad_aabb_mm(pad)
    if not _aabb_overlaps(pbb, region["bbox"], tol=tol):
        return False
    cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
    if _point_in_region_even_odd(cx, cy, region):
        return True
    kind = _pad_shape_kind(pad)
    if kind == "circle":
        return _point_in_region_or_on_edge(cx, cy, region, tol=float(pad["radius_mm"]) + tol)
    for ring in region["rings"]:
        if not _aabb_overlaps(pbb, ring["bbox"], tol=tol):
            continue
        if any(
            pbb[0] - tol <= vx <= pbb[2] + tol
            and pbb[1] - tol <= vy <= pbb[3] + tol
            and _point_in_pad(vx, vy, pad, tol=tol)
            for vx, vy in ring["pts"]
        ):
            return True
        for ax, ay, bx, by in _ring_segs_for_y(ring, pbb[1] - tol, pbb[3] + tol):
            if max(ax, bx) + tol < pbb[0] or min(ax, bx) - tol > pbb[2]:
                continue
            if _pad_to_segment_dist(pad, ax, ay, bx, by) <= tol:
                return True
    return False


def _region_touches_region(
    reg_a: dict[str, Any], reg_b: dict[str, Any], tol: float = GEOM_TOUCH_TOL_MM
) -> bool:
    if not _aabb_overlaps(reg_a["bbox"], reg_b["bbox"], tol=tol):
        return False
    # 1) Edge-to-edge contact between any rings of A and B (handles overlapping/touching holes & islands).
    for ra in reg_a["rings"]:
        rbb_a = ra["bbox"]
        if not _aabb_overlaps(rbb_a, reg_b["bbox"], tol=tol):
            continue
        for rb in reg_b["rings"]:
            rbb_b = rb["bbox"]
            if not _aabb_overlaps(rbb_a, rbb_b, tol=tol):
                continue
            ov_y0 = max(rbb_a[1], rbb_b[1]) - tol
            ov_y1 = min(rbb_a[3], rbb_b[3]) + tol
            ov_x0 = max(rbb_a[0], rbb_b[0]) - tol
            ov_x1 = min(rbb_a[2], rbb_b[2]) + tol
            segs_a = [
                s
                for s in _ring_segs_for_y(ra, ov_y0, ov_y1)
                if max(s[0], s[2]) >= ov_x0 and min(s[0], s[2]) <= ov_x1
            ]
            if not segs_a:
                continue
            segs_b = [
                s
                for s in _ring_segs_for_y(rb, ov_y0, ov_y1)
                if max(s[0], s[2]) >= ov_x0 and min(s[0], s[2]) <= ov_x1
            ]
            for ax1, ay1, ax2, ay2 in segs_a:
                for bx1, by1, bx2, by2 in segs_b:
                    if _segment_to_segment_dist(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2) <= tol:
                        return True
    # 2) Containment: a vertex of a ring in A lies inside solid copper of B (even-odd odd), or vice versa.
    for ra in reg_a["rings"]:
        for px, py in ra["pts"]:
            if _point_in_region_even_odd(px, py, reg_b):
                return True
    for rb in reg_b["rings"]:
        for px, py in rb["pts"]:
            if _point_in_region_even_odd(px, py, reg_a):
                return True
    return False


def _infer_copper_stack(
    copper_stack_order: list[int] | None,
    pads: list[dict[str, Any]],
    tracks_by_net: dict[str, list[dict[str, Any]]],
    pours_by_net: dict[str, list[dict[str, Any]]],
) -> list[int]:
    if copper_stack_order:
        return [int(lid) for lid in copper_stack_order]
    seen_layers: set[int] = {1, 2}
    for p in pads:
        lid = int(p.get("layer_id") or 0)
        if lid and lid != 12:
            seen_layers.add(lid)
    for ts in tracks_by_net.values():
        for t in ts:
            lid = int(t.get("layer_id") or 0)
            if lid and lid != 12:
                seen_layers.add(lid)
    for ps in pours_by_net.values():
        for pr in ps:
            lid = int(pr.get("layer_id") or 0)
            if lid and lid != 12:
                seen_layers.add(lid)
    inners = sorted(lid for lid in seen_layers if lid not in (1, 2))
    return [1, *inners, 2]


def _resolve_via_layers(via: dict[str, Any], copper_stack: list[int]) -> tuple[bool, set[int]]:
    """Return `(span_known, connected_layer_ids)` for a via; never auto-bridge unknown spans."""
    if via.get("layer_span_known") is False:
        return False, set()
    if via.get("plated") is False:
        return True, set()
    if isinstance(via.get("connected_layers"), list):
        return True, {int(lid) for lid in via["connected_layers"]}

    via_type = str(via.get("via_type") or "").strip().upper()
    raw_unused = via.get("unused_inner_layers")
    unused: set[int] = set()
    if raw_unused is not None:
        if not isinstance(raw_unused, list):
            return False, set()
        for entry in raw_unused:
            lid = _parse_optional_layer_id(entry)
            if lid is None:
                return False, set()
            unused.add(lid)

    from_raw = via.get("from_layer")
    to_raw = via.get("to_layer")
    if from_raw is not None or to_raw is not None:
        fl = _parse_optional_layer_id(from_raw)
        tl = _parse_optional_layer_id(to_raw)
        if fl is None or tl is None or fl not in copper_stack or tl not in copper_stack:
            return False, set()
        i1, i2 = copper_stack.index(fl), copper_stack.index(tl)
        lo, hi = (i1, i2) if i1 <= i2 else (i2, i1)
        return True, {lid for lid in copper_stack[lo : hi + 1] if lid not in unused or lid in (fl, tl)}

    if via_type in THROUGH_VIA_TYPES:
        return True, {lid for lid in copper_stack if lid not in unused}
    return False, set()


def _pad_copper_layers(pad: dict[str, Any], copper_stack: list[int]) -> set[int]:
    pl = int(pad["layer_id"])
    if pl == 12:
        # Only plated through-hole pads bridge across all copper layers.
        if pad.get("plated", True) is False:
            return set()
        return set(copper_stack)
    return {pl}


def _check_dfm_04_connectivity(
    netlist: dict[str, list[dict[str, str]]],
    pads: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    tracks_by_net: dict[str, list[dict[str, Any]]],
    pours_by_net: dict[str, list[dict[str, Any]]],
    pad_net_pins: list[dict[str, Any]] | None = None,
    copper_stack_order: list[int] | None = None,
    unverified_arcs: list[dict[str, Any]] | None = None,
    outline_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clip_closed_segs: list[tuple[float, float, float, float]] = (
        outline_info["closed_segments"]
        if (
            isinstance(outline_info, dict)
            and outline_info.get("is_closed")
            and outline_info.get("closed_segments")
        )
        else []
    )
    pads_by_net: dict[str, list[dict[str, Any]]] = {}
    for pad in pads:
        net = str(pad.get("net") or "").strip()
        if net:
            pads_by_net.setdefault(net, []).append(pad)

    vias_by_net: dict[str, list[dict[str, Any]]] = {}
    for v in vias:
        net = str(v.get("net") or "").strip()
        if net:
            vias_by_net.setdefault(net, []).append(v)

    expected_pins_by_net: dict[str, set[str]] = {}
    for net, items in netlist.items():
        if not net:
            continue
        for p in items:
            des = str(p.get("designator") or "").strip()
            pnum = str(p.get("pin_number") or "").strip()
            if des and pnum:
                expected_pins_by_net.setdefault(net, set()).add(f"{des}.{pnum}")
    for entry in pad_net_pins or []:
        net = str(entry.get("net") or "").strip()
        pin_id = str(entry.get("pin_id") or "").strip()
        if net and pin_id:
            expected_pins_by_net.setdefault(net, set()).add(pin_id)

    # Infer copper stack order when omitted (direct unit-test callers).
    copper_stack = _infer_copper_stack(copper_stack_order, pads, tracks_by_net, pours_by_net)

    all_nets = sorted(
        {n for n in netlist if n} | set(pads_by_net.keys()) | set(expected_pins_by_net.keys())
    )
    findings: list[dict[str, Any]] = []
    fail_count = 0
    warn_count = 0
    routed_count = 0

    # Board-wide unverified geometry ledger (G07): separates "connected via known copper"
    # from "geometry coverage complete".
    unverified_pour_items: list[dict[str, Any]] = []
    unverified_via_items: list[dict[str, Any]] = []
    unverified_arc_items: list[dict[str, Any]] = []
    seen_unv_pours: set[tuple[str, str, int, str]] = set()
    seen_unv_vias: set[tuple[str, str]] = set()
    seen_unv_arcs: set[tuple[str, str]] = set()

    def _record_unv_pour(net_name: str, pour: dict[str, Any]) -> None:
        pid = str(pour.get("pour_id") or pour.get("id") or "?")
        lid = int(pour.get("layer_id") or 0)
        reason = str(pour.get("reason") or "unspecified_pour_geometry")
        key = (net_name, pid, lid, reason)
        if key in seen_unv_pours:
            return
        seen_unv_pours.add(key)
        entry: dict[str, Any] = {"kind": "pour", "net": net_name, "id": pid, "layer_id": lid, "reason": reason}
        if pour.get("chord_error_mm"):
            entry["chord_error_mm"] = float(pour["chord_error_mm"])
        unverified_pour_items.append(entry)

    def _record_unv_via(net_name: str, via: dict[str, Any]) -> None:
        vid = str(via.get("id") or "?")
        key = (net_name, vid)
        if key in seen_unv_vias:
            return
        seen_unv_vias.add(key)
        unverified_via_items.append(
            {"kind": "via", "net": net_name, "id": vid, "reason": "unknown_layer_span_or_plating"}
        )

    for arc in unverified_arcs or []:
        if not isinstance(arc, dict):
            continue
        aid = str(arc.get("parent_id") or arc.get("id") or "?")
        anet = str(arc.get("net") or "").strip()
        key = (anet, aid)
        if key in seen_unv_arcs:
            continue
        seen_unv_arcs.add(key)
        entry = {
            "kind": "arc",
            "net": anet,
            "id": aid,
            "layer_id": int(arc.get("layer_id") or 0),
            "reason": str(arc.get("reason") or "unverified_arc"),
        }
        if arc.get("chord_error_mm") is not None:
            entry["chord_error_mm"] = float(arc["chord_error_mm"])
        unverified_arc_items.append(entry)

    # Scan orphan/non-multi-pad nets too so board-wide geometry gaps are never hidden.
    for p_net, net_pours in pours_by_net.items():
        if p_net in all_nets:
            continue
        for pour in net_pours:
            if int(pour.get("layer_id") or 0) <= 0 or pour.get("geometry_status") != "polygon":
                _record_unv_pour(str(p_net or ""), pour)
    for v_net, net_vs in vias_by_net.items():
        if v_net in all_nets:
            continue
        for v in net_vs:
            ok, _ = _resolve_via_layers(v, copper_stack)
            if not ok:
                _record_unv_via(str(v_net or ""), v)

    for net in all_nets:
        geom_pads = pads_by_net.get(net, [])
        geom_pin_ids = {p["pin_id"] for p in geom_pads}
        expected_pin_ids = expected_pins_by_net.get(net, set())
        missing_pin_ids = sorted(expected_pin_ids - geom_pin_ids)
        unique_pin_ids = sorted(geom_pin_ids | expected_pin_ids)
        tracks = tracks_by_net.get(net, [])
        net_vias = vias_by_net.get(net, [])
        pours = pours_by_net.get(net, [])

        # Always partition pours & resolve via spans so board-wide unverified geometry is captured
        # even for single-pad nets or nets with missing pad geometry.
        known_pours: list[dict[str, Any]] = []
        unknown_pours: list[dict[str, Any]] = []
        pour_spoke_tracks: list[dict[str, Any]] = []
        for pour in pours:
            layer_id = int(pour.get("layer_id") or 0)
            if layer_id <= 0 or pour.get("geometry_status") != "polygon":
                unknown_pours.append(pour)
                _record_unv_pour(net, pour)
                continue
            raw_regions = pour.get("regions_mm")
            added = False
            if isinstance(raw_regions, list) and raw_regions:
                for raw_reg in raw_regions:
                    if not isinstance(raw_reg, dict):
                        continue
                    raw_rings = raw_reg.get("rings_mm")
                    if not isinstance(raw_rings, list) or not raw_rings:
                        continue
                    parsed_rings = [
                        [(float(pt[0]), float(pt[1])) for pt in rr]
                        for rr in raw_rings
                        if isinstance(rr, list) and len(rr) >= 3
                    ]
                    pre_comps = raw_reg.get("components") if len(parsed_rings) == len(raw_rings) else None
                    compiled_list = _compile_pour_components(layer_id, parsed_rings, precomputed_components=pre_comps)
                    if compiled_list:
                        known_pours.extend(compiled_list)
                        added = True
            else:
                polys = pour.get("polygons_mm")
                if isinstance(polys, list) and polys:
                    for raw_poly in polys:
                        if isinstance(raw_poly, list) and len(raw_poly) >= 3:
                            poly = [(float(pt[0]), float(pt[1])) for pt in raw_poly]
                            compiled = _compile_pour_region(layer_id, [poly])
                            if compiled is not None:
                                known_pours.append(compiled)
                                added = True
            if added:
                raw_spokes = pour.get("stroke_segments_mm")
                if isinstance(raw_spokes, list):
                    for sp in raw_spokes:
                        if isinstance(sp, dict) and all(k in sp for k in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")):
                            pour_spoke_tracks.append(
                                {
                                    "layer_id": int(sp.get("layer_id") or layer_id),
                                    "x1_mm": float(sp["x1_mm"]),
                                    "y1_mm": float(sp["y1_mm"]),
                                    "x2_mm": float(sp["x2_mm"]),
                                    "y2_mm": float(sp["y2_mm"]),
                                    "width_mm": float(sp.get("width_mm") or 0.0),
                                    "kind": "pour_spoke",
                                }
                            )
            else:
                unknown_pours.append(pour)
                _record_unv_pour(net, pour)

        via_spans: list[tuple[bool, set[int]]] = [_resolve_via_layers(v, copper_stack) for v in net_vias]
        unknown_span_vias = [net_vias[i] for i, (ok, _) in enumerate(via_spans) if not ok]
        for uv in unknown_span_vias:
            _record_unv_via(net, uv)

        # Check physical pad geometry coverage BEFORE single-pad downgrade or routed check.
        if missing_pin_ids:
            fail_count += 1
            findings.append(
                {
                    "code": "PAD_GEOMETRY_MISSING",
                    "severity": "fail",
                    "target": net,
                    "message": (
                        f"网络 '{net}' 缺失 {len(missing_pin_ids)} 个焊盘的物理几何"
                        f"（{', '.join(missing_pin_ids[:8])}），无法核验完整连通性（禁止判为已布通或降级单端警告）"
                    ),
                    "evidence": {
                        "net": net,
                        "expected_pins": sorted(expected_pin_ids),
                        "present_geom_pins": sorted(geom_pin_ids),
                        "missing_pins": missing_pin_ids,
                    },
                }
            )
            continue

        if len(unique_pin_ids) == 1:
            if not NC_NET_RE.match(net):
                warn_count += 1
                findings.append(
                    {
                        "code": "SINGLE_PAD_FLOATING_NET",
                        "severity": "warn",
                        "target": net,
                        "message": f"单端悬空网络 '{net}' 仅连接 1 个焊盘（{unique_pin_ids[0]}）且非 NC 命名，疑似原理图错标网络名",
                        "evidence": {"net": net, "pins": unique_pin_ids},
                    }
                )
            continue

        if len(unique_pin_ids) < 2:
            continue

        raw_effective_tracks = [*tracks, *pour_spoke_tracks] if pour_spoke_tracks else tracks
        excluded_out_of_board_tracks = 0
        clipped_track_ids: list[str] = []
        if clip_closed_segs:
            effective_tracks: list[dict[str, Any]] = []
            seen_clipped_ids: set[str] = set()
            for t in raw_effective_tracks:
                if t.get("kind") == "pour_spoke":
                    effective_tracks.append(t)
                    continue
                if not all(_is_finite_num(t.get(k)) for k in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")):
                    continue
                x1, y1 = float(t["x1_mm"]), float(t["y1_mm"])
                x2, y2 = float(t["x2_mm"]), float(t["y2_mm"])
                arc_spec = _parse_arc_spec(t.get("arc_spec")) if str(t.get("kind") or "").lower() == "arc" else None
                if arc_spec is not None:
                    inside_segs, was_clipped = _clip_arc_to_closed_outline(arc_spec, clip_closed_segs)
                else:
                    inside_segs, was_clipped = _clip_segment_to_closed_outline(x1, y1, x2, y2, clip_closed_segs)
                if was_clipped:
                    excluded_out_of_board_tracks += 1
                    tid = _base_primitive_id(t)
                    if tid and tid not in seen_clipped_ids:
                        seen_clipped_ids.add(tid)
                        clipped_track_ids.append(tid)
                for sx1, sy1, sx2, sy2 in inside_segs:
                    effective_tracks.append(
                        {
                            **t,
                            "x1_mm": sx1,
                            "y1_mm": sy1,
                            "x2_mm": sx2,
                            "y2_mm": sy2,
                        }
                    )
        else:
            effective_tracks = raw_effective_tracks
        pad_layers: list[set[int]] = [_pad_copper_layers(p, copper_stack) for p in geom_pads]

        # Always run physical copper Union-Find BEFORE declaring UNROUTED_NET so directly
        # overlapping/touching same-net pads connect even when there are no tracks or pours.
        n_pads = len(geom_pads)
        n_tracks = len(effective_tracks)
        n_vias = len(net_vias)
        n_pours = len(known_pours)
        uf = _UnionFind(n_pads + n_tracks + n_vias + n_pours)
        t_off = n_pads
        v_off = n_pads + n_tracks
        p_off = n_pads + n_tracks + n_vias

        # Track <-> Track (same layer; exact sum of half-widths + 1 um rounding tol)
        for i in range(n_tracks):
            ti = effective_tracks[i]
            li = int(ti["layer_id"])
            hw_i = max(0.0, float(ti.get("width_mm") or 0.0) / 2.0)
            for j in range(i + 1, n_tracks):
                tj = effective_tracks[j]
                if int(tj["layer_id"]) != li:
                    continue
                hw_j = max(0.0, float(tj.get("width_mm") or 0.0) / 2.0)
                if clip_closed_segs:
                    pa, pb, d = _closest_points_between_segments(
                        ti["x1_mm"], ti["y1_mm"], ti["x2_mm"], ti["y2_mm"],
                        tj["x1_mm"], tj["y1_mm"], tj["x2_mm"], tj["y2_mm"],
                    )
                    if d <= hw_i + hw_j + GEOM_TOUCH_TOL_MM and not (
                        d > 1e-9 and _bridge_crosses_outline_or_outside(pa, pb, clip_closed_segs)
                    ):
                        uf.union(t_off + i, t_off + j)
                else:
                    d = _segment_to_segment_dist(
                        ti["x1_mm"], ti["y1_mm"], ti["x2_mm"], ti["y2_mm"],
                        tj["x1_mm"], tj["y1_mm"], tj["x2_mm"], tj["y2_mm"],
                    )
                    if d <= hw_i + hw_j + GEOM_TOUCH_TOL_MM:
                        uf.union(t_off + i, t_off + j)

        # Track <-> Via (respecting via plating, layer span, and unused inner layers)
        for vi, v in enumerate(net_vias):
            span_ok, v_layers = via_spans[vi]
            if not span_ok or not v_layers:
                continue
            vx, vy = float(v["cx_mm"]), float(v["cy_mm"])
            vr = max(0.0, float(v.get("outer_diameter_mm") or 0.0) / 2.0)
            for ti_idx, t in enumerate(effective_tracks):
                if int(t["layer_id"]) not in v_layers:
                    continue
                tw_half = max(0.0, float(t.get("width_mm") or 0.0) / 2.0)
                if clip_closed_segs:
                    qx, qy, d = _closest_point_on_seg(vx, vy, t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"])
                    if d <= vr + tw_half + GEOM_TOUCH_TOL_MM and not (
                        d > 1e-9 and _bridge_crosses_outline_or_outside((vx, vy), (qx, qy), clip_closed_segs)
                    ):
                        uf.union(v_off + vi, t_off + ti_idx)
                else:
                    d = _point_to_segment_dist(vx, vy, t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"])
                    if d <= vr + tw_half + GEOM_TOUCH_TOL_MM:
                        uf.union(v_off + vi, t_off + ti_idx)

        # Via <-> Via (overlapping layer spans and touching copper rings)
        for i in range(n_vias):
            ok_i, layers_i = via_spans[i]
            if not ok_i or not layers_i:
                continue
            vi = net_vias[i]
            r_i = max(0.0, float(vi.get("outer_diameter_mm") or 0.0) / 2.0)
            for j in range(i + 1, n_vias):
                ok_j, layers_j = via_spans[j]
                if not ok_j or not (layers_i & layers_j):
                    continue
                vj = net_vias[j]
                r_j = max(0.0, float(vj.get("outer_diameter_mm") or 0.0) / 2.0)
                if math.hypot(float(vi["cx_mm"]) - float(vj["cx_mm"]), float(vi["cy_mm"]) - float(vj["cy_mm"])) <= r_i + r_j + GEOM_TOUCH_TOL_MM:
                    uf.union(v_off + i, v_off + j)

        # Pour <-> Pour (same layer only, even-odd multi-ring, 1 um rounding tol)
        for i in range(n_pours):
            reg_i = known_pours[i]
            li = int(reg_i["layer_id"])
            for j in range(i + 1, n_pours):
                reg_j = known_pours[j]
                if not _layers_compatible(li, int(reg_j["layer_id"])):
                    continue
                if _region_touches_region(reg_i, reg_j, tol=GEOM_TOUCH_TOL_MM):
                    uf.union(p_off + i, p_off + j)

        # Pour <-> Track (same layer) & Pour <-> Via (layer span checked)
        for qi, reg_q in enumerate(known_pours):
            ql = int(reg_q["layer_id"])
            for ti_idx, t in enumerate(effective_tracks):
                if not _layers_compatible(ql, int(t["layer_id"])):
                    continue
                tol = max(0.0, float(t.get("width_mm") or 0.0) / 2.0) + GEOM_TOUCH_TOL_MM
                if _segment_touches_region(t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"], reg_q, tol=tol):
                    uf.union(p_off + qi, t_off + ti_idx)
            for vi, v in enumerate(net_vias):
                span_ok, v_layers = via_spans[vi]
                if not span_ok or ql not in v_layers:
                    continue
                vr = max(0.0, float(v.get("outer_diameter_mm") or 0.0) / 2.0)
                if _point_in_region_or_on_edge(float(v["cx_mm"]), float(v["cy_mm"]), reg_q, tol=vr + GEOM_TOUCH_TOL_MM):
                    uf.union(p_off + qi, v_off + vi)

        # Pad <-> Track / Via / Pour / Pad using exact copper shapes + GEOM_TOUCH_TOL_MM
        for pi, pad in enumerate(geom_pads):
            p_layers = pad_layers[pi]
            if not p_layers:
                continue
            pad_approx = pad.get("geometry_approx") == "rotated_rect_bbox_conservative"
            min_x, min_y, max_x, max_y = _pad_aabb_mm(pad)
            if not pad_approx:
                for ti_idx, t in enumerate(effective_tracks):
                    if int(t["layer_id"]) not in p_layers:
                        continue
                    tw_half = max(0.0, float(t.get("width_mm") or 0.0) / 2.0)
                    tol = tw_half + GEOM_TOUCH_TOL_MM
                    if not _segment_intersects_or_near_aabb(
                        t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"], min_x, min_y, max_x, max_y, tol=tol
                    ):
                        continue
                    if clip_closed_segs:
                        pad_pt, seg_pt, d = _closest_points_pad_to_segment(
                            pad, t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"]
                        )
                        if d <= tol and not (
                            d > 1e-9 and _bridge_crosses_outline_or_outside(pad_pt, seg_pt, clip_closed_segs)
                        ):
                            uf.union(pi, t_off + ti_idx)
                    elif _pad_to_segment_dist(pad, t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"]) <= tol:
                        uf.union(pi, t_off + ti_idx)
                for vi, v in enumerate(net_vias):
                    span_ok, v_layers = via_spans[vi]
                    if not span_ok or not (p_layers & v_layers):
                        continue
                    vr = max(0.0, float(v.get("outer_diameter_mm") or 0.0) / 2.0)
                    tol = vr + GEOM_TOUCH_TOL_MM
                    vx, vy = float(v["cx_mm"]), float(v["cy_mm"])
                    if _point_to_aabb_dist(vx, vy, min_x, min_y, max_x, max_y) > tol:
                        continue
                    if _pad_to_point_dist(pad, vx, vy) <= tol:
                        uf.union(pi, v_off + vi)
                for qi, reg_q in enumerate(known_pours):
                    if int(reg_q["layer_id"]) not in p_layers:
                        continue
                    if _pad_touches_region(pad, reg_q, tol=GEOM_TOUCH_TOL_MM):
                        uf.union(pi, p_off + qi)
            for pj in range(pi + 1, n_pads):
                if not (p_layers & pad_layers[pj]):
                    continue
                if _pads_touch(pad, geom_pads[pj], tol=GEOM_TOUCH_TOL_MM):
                    uf.union(pi, pj)

        # Group pads by connected component root.
        clusters: dict[int, set[str]] = {}
        for pi, pad in enumerate(geom_pads):
            clusters.setdefault(uf.find(pi), set()).add(pad["pin_id"])

        # Explicit contract (P0-03): if a net is already fully connected using ONLY tracks,
        # vias, direct pad contact, and/or verifiable solid pours, do NOT falsely block it even
        # when unrelated unknown-geometry pours or unknown-span vias coexist on the same net.
        if len(clusters) == 1:
            routed_count += 1
            continue

        fail_count += 1
        groups = sorted([sorted(g) for g in clusters.values()], key=lambda g: g[0])
        if unknown_pours:
            reasons = sorted({str(p.get("reason") or "unspecified_pour_geometry") for p in unknown_pours})
            findings.append(
                {
                    "code": "POUR_GEOMETRY_UNKNOWN",
                    "severity": "fail",
                    "target": net,
                    "message": (
                        f"网络 '{net}' 存在 {len(groups)} 个未由走线/已知铺铜连通的焊盘簇"
                        f"（{' | '.join(','.join(g) for g in groups)}），且存在 {len(unknown_pours)} 处"
                        f"无法验证拓扑的同名铺铜（原因：{', '.join(reasons)}），请人工复核连通性（禁止自动放行）"
                    ),
                    "evidence": {
                        "net": net,
                        "islands": groups,
                        "unknown_pour_count": len(unknown_pours),
                        "unknown_pour_reasons": reasons,
                    },
                }
            )
        elif unknown_span_vias:
            findings.append(
                {
                    "code": "VIA_LAYER_SPAN_UNKNOWN",
                    "severity": "fail",
                    "target": net,
                    "message": (
                        f"网络 '{net}' 存在 {len(groups)} 个未连通焊盘簇，且存在 {len(unknown_span_vias)} 个"
                        "层跨度或镀铜属性无法核实的过孔（已停止自动跨层连通，禁止自动放行）"
                    ),
                    "evidence": {
                        "net": net,
                        "islands": groups,
                        "unknown_via_ids": [str(v.get("id") or "?") for v in unknown_span_vias],
                    },
                }
            )
        elif (not tracks and not pours and not net_vias) or (
            excluded_out_of_board_tracks > 0 and not effective_tracks and not pours and not net_vias
        ):
            ev_unr: dict[str, Any] = {"net": net, "pins": unique_pin_ids}
            msg_extra = ""
            if excluded_out_of_board_tracks > 0:
                ev_unr["excluded_out_of_board_track_count"] = excluded_out_of_board_tracks
                ev_unr["clipped_track_ids"] = clipped_track_ids[:20]
                msg_extra = "（板外/穿槽走线已剔除，不计入成品板连通）"
            findings.append(
                {
                    "code": "UNROUTED_NET",
                    "severity": "fail",
                    "target": net,
                    "message": (
                        f"网络 '{net}' 连接 {len(unique_pin_ids)} 个焊盘（{', '.join(unique_pin_ids[:8])}），"
                        f"但未检测到有效的板内铜走线、过孔或同名铺铜（飞线未连）{msg_extra}"
                    ),
                    "evidence": ev_unr,
                }
            )
        else:
            ev_isl: dict[str, Any] = {"net": net, "islands": groups}
            msg_extra = ""
            if excluded_out_of_board_tracks > 0:
                ev_isl["excluded_out_of_board_track_count"] = excluded_out_of_board_tracks
                ev_isl["clipped_track_ids"] = clipped_track_ids[:20]
                msg_extra = "（板外/穿槽走线已剔除，不计入成品板连通）"
            findings.append(
                {
                    "code": "DISCONNECTED_NET_ISLANDS",
                    "severity": "fail",
                    "target": net,
                    "message": (
                        f"网络 '{net}' 存在 {len(groups)} 个未连通的焊盘簇（疑似断路/遗漏飞线）："
                        + " | ".join(",".join(g) for g in groups)
                        + msg_extra
                    ),
                    "evidence": ev_isl,
                }
            )

    dynamic_uncovered: list[str] = []
    if unverified_pour_items:
        dynamic_uncovered.append("unknown_pour_geometry_connectivity")
    if unverified_via_items:
        dynamic_uncovered.append("unknown_span_via_connectivity")
    if unverified_arc_items:
        dynamic_uncovered.append("unverified_arc_track_connectivity")
    geometry_coverage_complete = not (unverified_pour_items or unverified_via_items or unverified_arc_items)
    unverified_geometry = {
        "geometry_coverage_complete": geometry_coverage_complete,
        "unknown_pour_count": len(unverified_pour_items),
        "unknown_via_count": len(unverified_via_items),
        "unknown_arc_count": len(unverified_arc_items),
        "items": [*unverified_pour_items, *unverified_via_items, *unverified_arc_items],
    }

    status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"
    if status == "PASS":
        msg = (
            f"全部 {routed_count} 条多焊盘网络已连通，无未布线或单端悬空网络"
            if geometry_coverage_complete
            else (
                f"全部 {routed_count} 条多焊盘网络已通过已知铜图元连通，"
                f"但板内仍存在未验证几何（铺铜 {len(unverified_pour_items)} / 未知跨度过孔 {len(unverified_via_items)} / "
                f"未验证圆弧 {len(unverified_arc_items)}），几何覆盖不完整，请复核原生 DRC"
            )
        )
        findings.append(
            {
                "code": "ROUTING_CONNECTIVITY_OK",
                "severity": "info",
                "message": msg,
                "evidence": {
                    "routed_nets": routed_count,
                    "total_nets": len(all_nets),
                    "geometry_coverage_complete": geometry_coverage_complete,
                },
            }
        )
    if not geometry_coverage_complete and status != "FAIL":
        findings.append(
            {
                "code": "DFM04_UNVERIFIED_GEOMETRY_NOTE",
                "severity": "info",
                "message": (
                    f"存在未验证几何对象（铺铜 {len(unverified_pour_items)} 处、未知跨度过孔 {len(unverified_via_items)} 个、"
                    f"未验证圆弧 {len(unverified_arc_items)} 条），已写入 uncovered_checks；"
                    "当前网络连通结论仅基于已验证铜图元，不代表几何覆盖完整。"
                ),
                "evidence": unverified_geometry,
            }
        )

    return {
        "rule_id": "DFM-04",
        "code": "ROUTING_CONNECTIVITY",
        "title": "电气连通性与未布线/悬空核查",
        "status": status,
        "routed_net_count": routed_count,
        "total_net_count": len(all_nets),
        "geometry_coverage_complete": geometry_coverage_complete,
        "unverified_geometry": unverified_geometry,
        "dynamic_uncovered_checks": dynamic_uncovered,
        "findings": findings,
    }


_SEG_SUFFIX_RE = re.compile(r"#\d+$")


def _base_primitive_id(prim: dict[str, Any]) -> str:
    pid = prim.get("parent_id")
    if isinstance(pid, str) and pid.strip():
        return pid.strip()
    raw_id = str(prim.get("id") or "?")
    if prim.get("kind") == "track":
        return _SEG_SUFFIX_RE.sub("", raw_id)
    return raw_id


def _angle_in_arc(theta: float, a0: float, sweep: float) -> bool:
    two_pi = 2.0 * math.pi
    if sweep >= 0.0:
        delta = (theta - a0) % two_pi
        return delta <= sweep + 1e-11 or (two_pi - delta) <= 1e-11
    delta = (a0 - theta) % two_pi
    return delta <= (-sweep) + 1e-11 or (two_pi - delta) <= 1e-11


def _point_to_arc_dist(px: float, py: float, spec: tuple[float, float, float, float, float]) -> float:
    cx, cy, r, a0, sw = spec
    sx, sy = cx + r * math.cos(a0), cy + r * math.sin(a0)
    ex, ey = cx + r * math.cos(a0 + sw), cy + r * math.sin(a0 + sw)
    best = min(math.hypot(px - sx, py - sy), math.hypot(px - ex, py - ey))
    dx, dy = px - cx, py - cy
    dc = math.hypot(dx, dy)
    if dc <= 1e-15:
        return min(best, r)
    if _angle_in_arc(math.atan2(dy, dx), a0, sw):
        best = min(best, abs(dc - r))
    return best


def _segment_to_arc_dist(
    x1: float, y1: float, x2: float, y2: float, spec: tuple[float, float, float, float, float]
) -> float:
    cx, cy, r, a0, sw = spec
    sx, sy = cx + r * math.cos(a0), cy + r * math.sin(a0)
    ex, ey = cx + r * math.cos(a0 + sw), cy + r * math.sin(a0 + sw)
    best = min(
        _point_to_arc_dist(x1, y1, spec),
        _point_to_arc_dist(x2, y2, spec),
        _point_to_segment_dist(sx, sy, x1, y1, x2, y2),
        _point_to_segment_dist(ex, ey, x1, y1, x2, y2),
    )
    dx, dy = x2 - x1, y2 - y1
    fx, fy = x1 - cx, y1 - cy
    aa = dx * dx + dy * dy
    if aa > 1e-18:
        t_c = -(fx * dx + fy * dy) / aa
        if t_c < 0.0:
            t_c = 0.0
        elif t_c > 1.0:
            t_c = 1.0
        px, py = x1 + t_c * dx, y1 + t_c * dy
        pdx, pdy = px - cx, py - cy
        dc = math.hypot(pdx, pdy)
        if dc <= 1e-15:
            best = min(best, r)
        elif _angle_in_arc(math.atan2(pdy, pdx), a0, sw):
            best = min(best, abs(dc - r))
        # Exact circle-segment intersections.
        bb = 2.0 * (fx * dx + fy * dy)
        cc = fx * fx + fy * fy - r * r
        disc = bb * bb - 4.0 * aa * cc
        if disc >= -1e-14:
            sd = math.sqrt(max(0.0, disc))
            for root_t in ((-bb - sd) / (2.0 * aa), (-bb + sd) / (2.0 * aa)):
                if -1e-12 <= root_t <= 1.0 + 1e-12:
                    tc = max(0.0, min(1.0, root_t))
                    ix, iy = x1 + tc * dx, y1 + tc * dy
                    if _angle_in_arc(math.atan2(iy - cy, ix - cx), a0, sw):
                        return 0.0
    return best


def _arc_to_arc_dist(
    spec_a: tuple[float, float, float, float, float],
    spec_b: tuple[float, float, float, float, float],
) -> float:
    cx1, cy1, r1, a1, sw1 = spec_a
    cx2, cy2, r2, a2, sw2 = spec_b
    s1x, s1y = cx1 + r1 * math.cos(a1), cy1 + r1 * math.sin(a1)
    e1x, e1y = cx1 + r1 * math.cos(a1 + sw1), cy1 + r1 * math.sin(a1 + sw1)
    s2x, s2y = cx2 + r2 * math.cos(a2), cy2 + r2 * math.sin(a2)
    e2x, e2y = cx2 + r2 * math.cos(a2 + sw2), cy2 + r2 * math.sin(a2 + sw2)
    best = min(
        _point_to_arc_dist(s1x, s1y, spec_b),
        _point_to_arc_dist(e1x, e1y, spec_b),
        _point_to_arc_dist(s2x, s2y, spec_a),
        _point_to_arc_dist(e2x, e2y, spec_a),
    )
    dc = math.hypot(cx2 - cx1, cy2 - cy1)
    if dc <= 1e-12:
        # Concentric arcs: check whether any radial overlaps both angular intervals.
        if (
            _angle_in_arc(a1, a2, sw2)
            or _angle_in_arc(a1 + sw1, a2, sw2)
            or _angle_in_arc(a2, a1, sw1)
            or _angle_in_arc(a2 + sw2, a1, sw1)
        ):
            best = min(best, abs(r1 - r2))
        return best
    ux, uy = (cx2 - cx1) / dc, (cy2 - cy1) / dc
    ang_pos = math.atan2(uy, ux)
    ang_neg = math.atan2(-uy, -ux)
    for ang1 in (ang_pos, ang_neg):
        if not _angle_in_arc(ang1, a1, sw1):
            continue
        p1x, p1y = cx1 + r1 * math.cos(ang1), cy1 + r1 * math.sin(ang1)
        for ang2 in (ang_pos, ang_neg):
            if _angle_in_arc(ang2, a2, sw2):
                p2x, p2y = cx2 + r2 * math.cos(ang2), cy2 + r2 * math.sin(ang2)
                best = min(best, math.hypot(p1x - p2x, p1y - p2y))
    if abs(r1 - r2) - 1e-12 <= dc <= r1 + r2 + 1e-12:
        a = (r1 * r1 - r2 * r2 + dc * dc) / (2.0 * dc)
        h2 = max(0.0, r1 * r1 - a * a)
        h = math.sqrt(h2)
        mx, my = cx1 + a * ux, cy1 + a * uy
        for sign in (1.0, -1.0):
            ix, iy = mx - sign * h * uy, my + sign * h * ux
            if _angle_in_arc(math.atan2(iy - cy1, ix - cx1), a1, sw1) and _angle_in_arc(
                math.atan2(iy - cy2, ix - cx2), a2, sw2
            ):
                return 0.0
    return best


def _arc_to_ellipse_dist_refined(spec: tuple[float, float, float, float, float], pad: dict[str, Any]) -> float:
    """Refine sub-arc to mathematical ellipse distance down to < 1e-6 mm chord error."""
    cx, cy, r, a0, sw = spec
    sx, sy = cx + r * math.cos(a0), cy + r * math.sin(a0)
    if _point_in_pad(sx, sy, pad, tol=0.0):
        return 0.0
    # Compute required uniform subdivision for 1e-6 mm sagitta (bounded to 128).
    max_sag = 1e-6
    if r <= max_sag:
        n = 4
    else:
        sin_q = math.sqrt(min(1.0, max_sag / (2.0 * r)))
        n = max(4, min(128, math.ceil(abs(sw) / max(4.0 * math.asin(sin_q), 1e-12))))
    best = float("inf")
    prev_x, prev_y = sx, sy
    for k in range(1, n + 1):
        ang = a0 + sw * (k / n)
        nx, ny = cx + r * math.cos(ang), cy + r * math.sin(ang)
        d = _segment_to_ellipse_dist(prev_x, prev_y, nx, ny, pad)
        if d < best:
            best = d
            if best <= 1e-12:
                return 0.0
        prev_x, prev_y = nx, ny
    return best


def _exact_subarc_clearance_mm(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Exact copper clearance (mm) when at least one primitive carries a circular `arc_spec`."""
    spec_a = a.get("arc_spec")
    spec_b = b.get("arc_spec")
    if spec_a is not None and spec_b is not None:
        return max(0.0, _arc_to_arc_dist(spec_a, spec_b) - a["r"] - b["r"])
    arc_p, other_p, spec = (a, b, spec_a) if spec_a is not None else (b, a, spec_b)
    os = other_p["shape"]
    if os == "circle":
        return max(0.0, _point_to_arc_dist(other_p["cx"], other_p["cy"], spec) - other_p["r"] - arc_p["r"])
    if os == "capsule":
        return max(
            0.0,
            _segment_to_arc_dist(other_p["x1"], other_p["y1"], other_p["x2"], other_p["y2"], spec)
            - other_p["r"]
            - arc_p["r"],
        )
    if os == "obb":
        pad = other_p["pad"]
        cx, cy, r, a0, _sw = spec
        if _point_in_pad(cx + r * math.cos(a0), cy + r * math.sin(a0), pad, tol=0.0):
            return 0.0
        corners = _pad_corners_mm(pad)
        best = float("inf")
        for i in range(4):
            p1, p2 = corners[i], corners[(i + 1) % 4]
            d = _segment_to_arc_dist(p1[0], p1[1], p2[0], p2[1], spec)
            if d < best:
                best = d
                if best <= 1e-12:
                    return 0.0
        return max(0.0, best - arc_p["r"])
    return max(0.0, _arc_to_ellipse_dist_refined(spec, other_p["pad"]) - arc_p["r"])


def _closest_point_on_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> tuple[float, float, float]:
    dx, dy = x2 - x1, y2 - y1
    denom = dx * dx + dy * dy
    if denom <= 1e-18:
        return x1, y1, math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / denom
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    qx, qy = x1 + t * dx, y1 + t * dy
    return qx, qy, math.hypot(px - qx, py - qy)


def _closest_points_between_prims(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Compute representative exact pinch coordinates for DFM-05 WARN/FAIL findings."""
    sa, sb = a["shape"], b["shape"]
    pa = (a["cx_mm"], a["cy_mm"])
    pb = (b["cx_mm"], b["cy_mm"])
    if sa == "circle" and sb == "circle":
        pa, pb = (a["cx"], a["cy"]), (b["cx"], b["cy"])
    elif sa == "circle" and sb == "capsule":
        qx, qy, _ = _closest_point_on_seg(a["cx"], a["cy"], b["x1"], b["y1"], b["x2"], b["y2"])
        pa, pb = (a["cx"], a["cy"]), (qx, qy)
    elif sa == "capsule" and sb == "circle":
        qx, qy, _ = _closest_point_on_seg(b["cx"], b["cy"], a["x1"], a["y1"], a["x2"], a["y2"])
        pa, pb = (qx, qy), (b["cx"], b["cy"])
    elif sa == "capsule" and sb == "capsule":
        cands = []
        for ex, ey in ((a["x1"], a["y1"]), (a["x2"], a["y2"])):
            qx, qy, d = _closest_point_on_seg(ex, ey, b["x1"], b["y1"], b["x2"], b["y2"])
            cands.append((d, (ex, ey), (qx, qy)))
        for ex, ey in ((b["x1"], b["y1"]), (b["x2"], b["y2"])):
            qx, qy, d = _closest_point_on_seg(ex, ey, a["x1"], a["y1"], a["x2"], a["y2"])
            cands.append((d, (qx, qy), (ex, ey)))
        _, pa, pb = min(cands, key=lambda item: item[0])
    return {
        "x_mm": round((pa[0] + pb[0]) * 0.5, 5),
        "y_mm": round((pa[1] + pb[1]) * 0.5, 5),
        "point_a_mm": [round(pa[0], 5), round(pa[1], 5)],
        "point_b_mm": [round(pb[0], 5), round(pb[1], 5)],
    }


def _prim_copper_clearance_mm(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Exact minimum edge-to-edge copper clearance (mm) between two copper primitives.

    Primitive kinds:
    - `'circle'`: `(cx, cy, r)` — vias and circular pads
    - `'capsule'`: `(x1, y1, x2, y2, r)` — track segments (half-width `r`) and oval/stadium pads
    - `'obb'`: `pad` dict — rotated rectangle pads
    - `'ellipse'`: `pad` dict — direct-call mathematical ellipse pads
    """
    sa, sb = a["shape"], b["shape"]
    if sa == "circle" and sb == "circle":
        return max(0.0, math.hypot(a["cx"] - b["cx"], a["cy"] - b["cy"]) - a["r"] - b["r"])
    if sa == "circle" and sb == "capsule":
        return max(0.0, _point_to_segment_dist(a["cx"], a["cy"], b["x1"], b["y1"], b["x2"], b["y2"]) - a["r"] - b["r"])
    if sa == "capsule" and sb == "circle":
        return max(0.0, _point_to_segment_dist(b["cx"], b["cy"], a["x1"], a["y1"], a["x2"], a["y2"]) - b["r"] - a["r"])
    if sa == "capsule" and sb == "capsule":
        return max(
            0.0,
            _segment_to_segment_dist(a["x1"], a["y1"], a["x2"], a["y2"], b["x1"], b["y1"], b["x2"], b["y2"])
            - a["r"]
            - b["r"],
        )
    if sa == "obb" and sb == "circle":
        return max(0.0, _pad_to_point_dist(a["pad"], b["cx"], b["cy"]) - b["r"])
    if sa == "circle" and sb == "obb":
        return max(0.0, _pad_to_point_dist(b["pad"], a["cx"], a["cy"]) - a["r"])
    if sa == "obb" and sb == "capsule":
        return max(0.0, _pad_to_segment_dist(a["pad"], b["x1"], b["y1"], b["x2"], b["y2"]) - b["r"])
    if sa == "capsule" and sb == "obb":
        return max(0.0, _pad_to_segment_dist(b["pad"], a["x1"], a["y1"], a["x2"], a["y2"]) - a["r"])
    if sa == "obb" and sb == "obb":
        return _obb_to_obb_dist(a["pad"], b["pad"])
    # Direct-call mathematical ellipse fallback via exact segment-to-ellipse / GJK.
    if sa == "ellipse" and sb == "circle":
        return max(0.0, _pad_to_point_dist(a["pad"], b["cx"], b["cy"]) - b["r"])
    if sa == "circle" and sb == "ellipse":
        return max(0.0, _pad_to_point_dist(b["pad"], a["cx"], a["cy"]) - a["r"])
    if sa == "ellipse" and sb == "capsule":
        return max(0.0, _segment_to_ellipse_dist(b["x1"], b["y1"], b["x2"], b["y2"], a["pad"]) - b["r"])
    if sa == "capsule" and sb == "ellipse":
        return max(0.0, _segment_to_ellipse_dist(a["x1"], a["y1"], a["x2"], a["y2"], b["pad"]) - a["r"])
    return _gjk_min_dist_pads(a["pad"], b["pad"])


def _cells_for_primitive(prim: dict[str, Any], margin: float, cell_size: float) -> set[tuple[int, int]]:
    inv = 1.0 / cell_size
    cells: set[tuple[int, int]] = set()
    if prim["shape"] == "capsule":
        x1, y1, x2, y2, r = prim["x1"], prim["y1"], prim["x2"], prim["y2"], prim["r"]
        pad_m = r + margin
        seg_len = math.hypot(x2 - x1, y2 - y1)
        steps = max(1, int(math.ceil(seg_len / cell_size))) if seg_len > 2.0 * cell_size else 1
        for k in range(steps):
            t0 = k / steps
            t1 = (k + 1) / steps
            sx0 = x1 + (x2 - x1) * t0
            sy0 = y1 + (y2 - y1) * t0
            sx1 = x1 + (x2 - x1) * t1
            sy1 = y1 + (y2 - y1) * t1
            gx0 = int(math.floor((min(sx0, sx1) - pad_m) * inv))
            gx1 = int(math.floor((max(sx0, sx1) + pad_m) * inv))
            gy0 = int(math.floor((min(sy0, sy1) - pad_m) * inv))
            gy1 = int(math.floor((max(sy0, sy1) + pad_m) * inv))
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    cells.add((gx, gy))
        return cells
    bx0, by0, bx1, by1 = prim["bbox"]
    gx0 = int(math.floor((bx0 - margin) * inv))
    gx1 = int(math.floor((bx1 + margin) * inv))
    gy0 = int(math.floor((by0 - margin) * inv))
    gy1 = int(math.floor((by1 + margin) * inv))
    for gx in range(gx0, gx1 + 1):
        for gy in range(gy0, gy1 + 1):
            cells.add((gx, gy))
    return cells


def _check_dfm_05_cross_net_clearance(
    pads: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    tracks_by_net: dict[str, list[dict[str, Any]]],
    copper_stack: list[int],
    *,
    cell_size_mm: float = SPATIAL_CELL_SIZE_MM,
    unverified_arcs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check same-layer different-net copper shorts and minimum clearances (DFM-05)."""
    primitives: list[dict[str, Any]] = []
    approx_pads: list[dict[str, Any]] = []
    unknown_span_vias: list[dict[str, Any]] = []
    unverified_arc_map: dict[tuple[str, str], dict[str, Any]] = {}

    for ua in unverified_arcs or []:
        if not isinstance(ua, dict):
            continue
        aid = str(ua.get("parent_id") or ua.get("id") or "?")
        anet = str(ua.get("net") or "").strip()
        key = (anet, aid)
        if key not in unverified_arc_map:
            entry = {
                "id": aid,
                "net": anet,
                "layer_id": int(ua.get("layer_id") or 0),
                "reason": str(ua.get("reason") or "unverified_arc"),
            }
            if ua.get("chord_error_mm") is not None:
                entry["chord_error_mm"] = float(ua["chord_error_mm"])
            unverified_arc_map[key] = entry

    for pad in pads:
        net = str(pad.get("net") or "").strip()
        if not net:
            continue
        p_layers = _pad_copper_layers(pad, copper_stack)
        if not p_layers:
            continue
        if pad.get("geometry_approx") == "rotated_rect_bbox_conservative":
            approx_pads.append(
                {
                    "id": str(pad.get("pin_id") or pad.get("designator") or "?"),
                    "net": net,
                    "layers": frozenset(p_layers),
                    "cx_mm": float(pad["cx_mm"]),
                    "cy_mm": float(pad["cy_mm"]),
                    "bbox": _pad_aabb_mm(pad),
                    "raw_pad_type": str(pad.get("raw_pad_type") or pad.get("shape") or "UNKNOWN"),
                }
            )
            continue
        kind = _pad_shape_kind(pad)
        cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
        bbox = _pad_aabb_mm(pad)
        base = {
            "kind": "pad",
            "id": str(pad.get("pin_id") or pad.get("designator") or "?"),
            "parent_id": str(pad.get("pin_id") or pad.get("designator") or "?"),
            "net": net,
            "layers": frozenset(p_layers),
            "cx_mm": cx,
            "cy_mm": cy,
            "bbox": bbox,
            "sag": 0.0,
            "arc_spec": None,
        }
        if kind == "circle":
            primitives.append({**base, "shape": "circle", "cx": cx, "cy": cy, "r": float(pad["radius_mm"])})
        elif kind == "oval":
            ax, ay, bx, by, r = _pad_stadium_segment(pad)
            primitives.append({**base, "shape": "capsule", "x1": ax, "y1": ay, "x2": bx, "y2": by, "r": r})
        elif kind == "ellipse":
            primitives.append({**base, "shape": "ellipse", "pad": pad})
        else:
            primitives.append({**base, "shape": "obb", "pad": pad})

    for via in vias:
        net = str(via.get("net") or "").strip()
        if not net:
            continue
        span_ok, v_layers = _resolve_via_layers(via, copper_stack)
        if not span_ok:
            unknown_span_vias.append(
                {"id": str(via.get("id") or "?"), "net": net, "reason": "unknown_layer_span_or_plating"}
            )
            continue
        if not v_layers:
            continue
        cx, cy = float(via["cx_mm"]), float(via["cy_mm"])
        r = max(0.0, float(via.get("outer_diameter_mm") or 0.0) / 2.0)
        vid = f"VIA:{via.get('id', '?')}"
        primitives.append(
            {
                "kind": "via",
                "id": vid,
                "parent_id": vid,
                "net": net,
                "layers": frozenset(v_layers),
                "cx_mm": cx,
                "cy_mm": cy,
                "bbox": (cx - r, cy - r, cx + r, cy + r),
                "shape": "circle",
                "cx": cx,
                "cy": cy,
                "r": r,
                "sag": 0.0,
                "arc_spec": None,
            }
        )

    for net, segs in tracks_by_net.items():
        net_s = str(net or "").strip()
        if not net_s:
            continue
        for idx, t in enumerate(segs):
            lid = int(t.get("layer_id") or 0)
            if lid <= 0:
                continue
            x1, y1 = float(t["x1_mm"]), float(t["y1_mm"])
            x2, y2 = float(t["x2_mm"]), float(t["y2_mm"])
            hw = max(0.0, float(t.get("width_mm") or 0.0) / 2.0)
            tid = str(t.get("id") or f"{net_s}:L{lid}:T{idx}")
            parent_id = str(t.get("parent_id") or _SEG_SUFFIX_RE.sub("", tid))
            sag = max(0.0, float(t.get("chord_error_mm") or 0.0)) if _is_finite_num(t.get("chord_error_mm")) else 0.0
            raw_spec = t.get("arc_spec")
            arc_spec: tuple[float, float, float, float, float] | None = None
            if isinstance(raw_spec, (list, tuple)) and len(raw_spec) == 5 and all(_is_finite_num(v) for v in raw_spec):
                arc_spec = (float(raw_spec[0]), float(raw_spec[1]), float(raw_spec[2]), float(raw_spec[3]), float(raw_spec[4]))
            arc_unv_flag = t.get("arc_unverified")
            is_arc_unverified = (
                arc_unv_flag is True
                or (arc_unv_flag is False and sag > POUR_ARC_MAX_SAG_MM + 2e-5)
                or (arc_unv_flag is None and sag > POUR_ARC_MAX_SAG_MM + 1e-6)
            )
            if is_arc_unverified:
                ukey = (net_s, parent_id)
                if ukey not in unverified_arc_map:
                    unverified_arc_map[ukey] = {
                        "id": parent_id,
                        "net": net_s,
                        "layer_id": lid,
                        "reason": "arc_chord_error_exceeds_limit",
                        "chord_error_mm": round(sag, 6),
                    }
            primitives.append(
                {
                    "kind": "track",
                    "id": tid,
                    "parent_id": parent_id,
                    "net": net_s,
                    "layers": frozenset({lid}),
                    "cx_mm": (x1 + x2) * 0.5,
                    "cy_mm": (y1 + y2) * 0.5,
                    "bbox": (min(x1, x2) - hw, min(y1, y2) - hw, max(x1, x2) + hw, max(y1, y2) + hw),
                    "shape": "capsule",
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                    "r": hw,
                    "sag": sag,
                    "arc_spec": arc_spec,
                }
            )

    # Expand each primitive by half the warn threshold + its chord-height upper bound (+ tiny guard)
    # so any pair whose TRUE copper distance is within `CROSS_NET_CLEARANCE_WARN_MM` shares >= 1 cell.
    base_margin = CROSS_NET_CLEARANCE_WARN_MM * 0.5 + 1e-4
    grids_by_layer: dict[int, dict[tuple[int, int], list[int]]] = {}
    checked_pairs: set[tuple[int, int]] = set()
    fail_by_pair: dict[tuple[Any, ...], dict[str, Any]] = {}
    raw_warn_hits: list[dict[str, Any]] = []
    raw_fail_pair_count = 0
    min_clearance_mm: float | None = None

    for i, prim_i in enumerate(primitives):
        sag_i = prim_i["sag"]
        cells = _cells_for_primitive(prim_i, base_margin + sag_i, cell_size_mm)
        net_i = prim_i["net"]
        bb_i = prim_i["bbox"]
        for lid in prim_i["layers"]:
            grid = grids_by_layer.setdefault(lid, {})
            for cell in cells:
                bucket = grid.get(cell)
                if bucket is not None:
                    for j in bucket:
                        pair = (j, i)
                        if pair in checked_pairs:
                            continue
                        prim_j = primitives[j]
                        if prim_j["net"] == net_i:
                            continue
                        checked_pairs.add(pair)
                        sag_sum = prim_j["sag"] + sag_i
                        if not _aabb_overlaps(prim_j["bbox"], bb_i, tol=CROSS_NET_CLEARANCE_WARN_MM + sag_sum):
                            continue
                        dist = _prim_copper_clearance_mm(prim_j, prim_i)
                        # Exact circular sub-arc verification whenever chord sagitta could cross warn threshold.
                        if (prim_j["arc_spec"] is not None or prim_i["arc_spec"] is not None) and (
                            dist - sag_sum < CROSS_NET_CLEARANCE_WARN_MM - EPS
                        ):
                            dist = _exact_subarc_clearance_mm(prim_j, prim_i)
                        if min_clearance_mm is None or dist < min_clearance_mm:
                            min_clearance_mm = dist
                        if dist >= CROSS_NET_CLEARANCE_WARN_MM - EPS:
                            continue
                        shared = sorted(prim_j["layers"] & prim_i["layers"])
                        layer_rep = shared[0] if shared else lid
                        base_a = _base_primitive_id(prim_j)
                        base_b = _base_primitive_id(prim_i)
                        ep_a = (prim_j["net"], base_a)
                        ep_b = (prim_i["net"], base_b)
                        pair_key = (layer_rep, ep_a, ep_b) if ep_a <= ep_b else (layer_rep, ep_b, ep_a)
                        loc = _closest_points_between_prims(prim_j, prim_i)
                        item_a = {
                            "kind": prim_j["kind"],
                            "id": prim_j["id"],
                            "parent_id": base_a,
                            "net": prim_j["net"],
                            "cx_mm": round(prim_j["cx_mm"], 5),
                            "cy_mm": round(prim_j["cy_mm"], 5),
                        }
                        item_b = {
                            "kind": prim_i["kind"],
                            "id": prim_i["id"],
                            "parent_id": base_b,
                            "net": prim_i["net"],
                            "cx_mm": round(prim_i["cx_mm"], 5),
                            "cy_mm": round(prim_i["cy_mm"], 5),
                        }
                        if dist <= CROSS_NET_SHORT_TOL_MM + 1e-9:
                            raw_fail_pair_count += 1
                            code = "CROSS_NET_SHORT"
                            threshold = CROSS_NET_SHORT_TOL_MM
                            rec = {
                                "raw_dist": dist,
                                "code": code,
                                "severity": "fail",
                                "layer_rep": layer_rep,
                                "shared": shared,
                                "threshold": threshold,
                                "item_a": item_a,
                                "item_b": item_b,
                                "location": loc,
                                "segment_hit_count": 1,
                            }
                            prev = fail_by_pair.get(pair_key)
                            if prev is None:
                                fail_by_pair[pair_key] = rec
                            else:
                                hits = prev["segment_hit_count"] + 1
                                if (dist, item_a["id"], item_b["id"]) < (
                                    prev["raw_dist"], prev["item_a"]["id"], prev["item_b"]["id"]
                                ):
                                    rec["segment_hit_count"] = hits
                                    fail_by_pair[pair_key] = rec
                                else:
                                    prev["segment_hit_count"] = hits
                        elif dist < CROSS_NET_CLEARANCE_FAIL_MM - EPS:
                            raw_fail_pair_count += 1
                            code = "CROSS_NET_CLEARANCE_FAIL"
                            threshold = CROSS_NET_CLEARANCE_FAIL_MM
                            rec = {
                                "raw_dist": dist,
                                "code": code,
                                "severity": "fail",
                                "layer_rep": layer_rep,
                                "shared": shared,
                                "threshold": threshold,
                                "item_a": item_a,
                                "item_b": item_b,
                                "location": loc,
                                "segment_hit_count": 1,
                            }
                            prev = fail_by_pair.get(pair_key)
                            if prev is None:
                                fail_by_pair[pair_key] = rec
                            else:
                                hits = prev["segment_hit_count"] + 1
                                if (dist, item_a["id"], item_b["id"]) < (
                                    prev["raw_dist"], prev["item_a"]["id"], prev["item_b"]["id"]
                                ):
                                    rec["segment_hit_count"] = hits
                                    fail_by_pair[pair_key] = rec
                                else:
                                    prev["segment_hit_count"] = hits
                        else:
                            raw_warn_hits.append(
                                {
                                    "pair_key": pair_key,
                                    "raw_dist": dist,
                                    "layer_rep": layer_rep,
                                    "shared": shared,
                                    "item_a": item_a,
                                    "item_b": item_b,
                                    "location": loc,
                                }
                            )
                    bucket.append(i)
                else:
                    grid[cell] = [i]

    findings: list[dict[str, Any]] = []
    short_count = 0
    clearance_fail_count = 0
    for rec in fail_by_pair.values():
        dist = rec["raw_dist"]
        layer_rep = rec["layer_rep"]
        item_a = rec["item_a"]
        item_b = rec["item_b"]
        code = rec["code"]
        hits = rec["segment_hit_count"]
        hit_note = f"（已按原始图元对归并 {hits} 处分段命中）" if hits > 1 else ""
        if code == "CROSS_NET_SHORT":
            short_count += 1
            msg = (
                f"层 L{layer_rep} 跨网短路：{item_a['kind']} {item_a['parent_id']}（网络 {item_a['net']}）"
                f"与 {item_b['kind']} {item_b['parent_id']}（网络 {item_b['net']}）"
                f"净铜距仅 {dist:.4f} mm（≤ {CROSS_NET_SHORT_TOL_MM:.3f} mm）{hit_note}"
            )
        else:
            clearance_fail_count += 1
            msg = (
                f"层 L{layer_rep} 异网铜距不足：{item_a['kind']} {item_a['parent_id']}（网络 {item_a['net']}）"
                f"与 {item_b['kind']} {item_b['parent_id']}（网络 {item_b['net']}）"
                f"净铜距 {dist:.4f} mm（低于 {CROSS_NET_CLEARANCE_FAIL_MM:.4f} mm / 3.5 mil 红线）{hit_note}"
            )
        findings.append(
            {
                "code": code,
                "severity": "fail",
                "target": f"{item_a['net']}<->{item_b['net']}",
                "layer_id": layer_rep,
                "clearance_mm": round(dist, 5),
                "message": msg,
                "evidence": {
                    "layer_id": layer_rep,
                    "shared_layers": rec["shared"],
                    "clearance_mm": round(dist, 5),
                    "threshold_mm": rec["threshold"],
                    "segment_hit_count": hits,
                    "worst_location_mm": rec["location"],
                    "item_a": item_a,
                    "item_b": item_b,
                },
            }
        )

    # Aggregate CROSS_NET_CLEARANCE_WARN by (layer_id, min(net_a, net_b), max(net_a, net_b), severity) (I02).
    warn_groups: dict[tuple[int, str, str, str], dict[str, Any]] = {}
    raw_warn_pair_count = 0
    for hit in raw_warn_hits:
        if hit["pair_key"] in fail_by_pair:
            continue
        raw_warn_pair_count += 1
        na = hit["item_a"]["net"]
        nb = hit["item_b"]["net"]
        net_lo, net_hi = (na, nb) if na <= nb else (nb, na)
        gkey = (hit["layer_rep"], net_lo, net_hi, "warn")
        grp = warn_groups.get(gkey)
        base_pair = (hit["item_a"]["parent_id"], hit["item_b"]["parent_id"])
        if grp is None:
            warn_groups[gkey] = {
                "worst": hit,
                "violation_pair_count": 1,
                "unique_base_pairs": {base_pair},
                "base_ids": {hit["item_a"]["parent_id"], hit["item_b"]["parent_id"]},
            }
        else:
            grp["violation_pair_count"] += 1
            grp["unique_base_pairs"].add(base_pair)
            grp["base_ids"].add(hit["item_a"]["parent_id"])
            grp["base_ids"].add(hit["item_b"]["parent_id"])
            prev = grp["worst"]
            cur_sort = (hit["raw_dist"], hit["item_a"]["parent_id"], hit["item_b"]["parent_id"], hit["item_a"]["id"], hit["item_b"]["id"])
            prev_sort = (prev["raw_dist"], prev["item_a"]["parent_id"], prev["item_b"]["parent_id"], prev["item_a"]["id"], prev["item_b"]["id"])
            if cur_sort < prev_sort:
                grp["worst"] = hit

    grouped_warn_count = len(warn_groups)
    for (layer_rep, net_lo, net_hi, _sev), grp in warn_groups.items():
        w = grp["worst"]
        dist = w["raw_dist"]
        item_a = w["item_a"]
        item_b = w["item_b"]
        v_count = grp["violation_pair_count"]
        u_pair_count = len(grp["unique_base_pairs"])
        sorted_ids = sorted(grp["base_ids"])
        loc = w["location"]
        msg = (
            f"层 L{layer_rep} 异网铜距偏紧：{net_lo} <-> {net_hi} "
            f"最差净铜距 {dist:.4f} mm（坐标 {loc['x_mm']:.3f},{loc['y_mm']:.3f} mm；"
            f"原始命中 {v_count} 对，去分段后 {u_pair_count} 对图元；"
            f"最差图元 {item_a['parent_id']} vs {item_b['parent_id']}；处于 3.5–5.0 mil 警戒区）"
        )
        findings.append(
            {
                "code": "CROSS_NET_CLEARANCE_WARN",
                "severity": "warn",
                "target": f"{net_lo}<->{net_hi}",
                "layer_id": layer_rep,
                "clearance_mm": round(dist, 5),
                "message": msg,
                "evidence": {
                    "layer_id": layer_rep,
                    "shared_layers": w["shared"],
                    "clearance_mm": round(dist, 5),
                    "threshold_mm": CROSS_NET_CLEARANCE_WARN_MM,
                    "violation_pair_count": v_count,
                    "unique_primitive_pair_count": u_pair_count,
                    "worst_location_mm": loc,
                    "base_primitive_ids": sorted_ids[:50],
                    "base_primitive_id_total": len(sorted_ids),
                    "item_a": item_a,
                    "item_b": item_b,
                },
            }
        )

    # Check unverified geometry (G03): skipped approximate pads, unknown-span vias, unverified arcs.
    dynamic_uncovered: list[str] = []
    if approx_pads:
        nearby_pairs: list[dict[str, Any]] = []
        nearby_pair_count = 0
        for idx_ap, ap in enumerate(approx_pads):
            ap_bb = ap["bbox"]
            for prim in primitives:
                if prim["net"] == ap["net"] or not (prim["layers"] & ap["layers"]):
                    continue
                if _aabb_overlaps(ap_bb, prim["bbox"], tol=CROSS_NET_CLEARANCE_WARN_MM + prim["sag"]):
                    nearby_pair_count += 1
                    if len(nearby_pairs) < 20:
                        nearby_pairs.append(
                            {
                                "approx_pad_id": ap["id"],
                                "approx_net": ap["net"],
                                "other_id": _base_primitive_id(prim),
                                "other_net": prim["net"],
                                "layers": sorted(ap["layers"] & prim["layers"]),
                            }
                        )
            for jdx in range(idx_ap + 1, len(approx_pads)):
                ap2 = approx_pads[jdx]
                if ap2["net"] == ap["net"] or not (ap2["layers"] & ap["layers"]):
                    continue
                if _aabb_overlaps(ap_bb, ap2["bbox"], tol=CROSS_NET_CLEARANCE_WARN_MM):
                    nearby_pair_count += 1
                    if len(nearby_pairs) < 20:
                        nearby_pairs.append(
                            {
                                "approx_pad_id": ap["id"],
                                "approx_net": ap["net"],
                                "other_id": ap2["id"],
                                "other_net": ap2["net"],
                                "layers": sorted(ap["layers"] & ap2["layers"]),
                            }
                        )
        pad_ids = [ap["id"] for ap in approx_pads]
        dynamic_uncovered.append("approx_pad_cross_net_clearance")
        findings.append(
            {
                "code": "DFM05_APPROX_PADS_UNVERIFIED",
                "severity": "warn",
                "target": "approx_pads",
                "layer_id": 0,
                "clearance_mm": None,
                "message": (
                    f"已跳过 {len(approx_pads)} 个近似异形焊盘（rotated_rect_bbox_conservative："
                    f"{', '.join(pad_ids[:8])}），发现 {nearby_pair_count} 对近邻/重叠异网包围盒候选；"
                    "未做精确铜距核查，禁止静默 PASS，必须执行嘉立创 EDA 原生 DRC 复核"
                ),
                "evidence": {
                    "skipped_approx_pads": len(approx_pads),
                    "pad_ids": pad_ids[:20],
                    "nearby_cross_net_pair_count": nearby_pair_count,
                    "nearby_cross_net_pairs": nearby_pairs,
                    "requires_native_drc": True,
                },
            }
        )

    if unknown_span_vias:
        via_ids = [v["id"] for v in unknown_span_vias]
        dynamic_uncovered.append("unknown_span_via_cross_net_clearance")
        findings.append(
            {
                "code": "DFM05_UNKNOWN_SPAN_VIAS_UNVERIFIED",
                "severity": "warn",
                "target": "unknown_span_vias",
                "layer_id": 0,
                "clearance_mm": None,
                "message": (
                    f"已跳过 {len(unknown_span_vias)} 个层跨度或镀铜属性未知的过孔（{', '.join(via_ids[:8])}），"
                    "未做精确跨层铜距核查，必须执行嘉立创 EDA 原生 DRC 复核"
                ),
                "evidence": {
                    "unknown_span_via_count": len(unknown_span_vias),
                    "via_ids": via_ids[:20],
                    "requires_native_drc": True,
                },
            }
        )

    unverified_arc_entries = sorted(unverified_arc_map.values(), key=lambda x: (x["layer_id"], x["net"], x["id"]))
    if unverified_arc_entries:
        arc_ids = [a["id"] for a in unverified_arc_entries]
        dynamic_uncovered.append("unverified_arc_track_cross_net_clearance")
        findings.append(
            {
                "code": "DFM05_UNVERIFIED_ARCS",
                "severity": "warn",
                "target": "unverified_arcs",
                "layer_id": 0,
                "clearance_mm": None,
                "message": (
                    f"存在 {len(unverified_arc_entries)} 条无法满足弦高误差上限或参数非法的圆弧走线"
                    f"（{', '.join(arc_ids[:8])}），禁止静默 PASS，必须执行嘉立创 EDA 原生 DRC 复核"
                ),
                "evidence": {
                    "unverified_arc_count": len(unverified_arc_entries),
                    "arcs": unverified_arc_entries[:20],
                    "requires_native_drc": True,
                },
            }
        )

    # Deterministic ordering: worst severity & smallest clearance first, then layer & ids.
    sev_order = {"fail": 0, "warn": 1, "info": 2}
    findings.sort(
        key=lambda f: (
            sev_order.get(f["severity"], 9),
            f["clearance_mm"] if f.get("clearance_mm") is not None else float("inf"),
            f.get("layer_id", 0),
            f["code"],
            f.get("target", ""),
        )
    )

    fail_total = short_count + clearance_fail_count
    has_unverified = bool(approx_pads or unknown_span_vias or unverified_arc_entries)
    status = "FAIL" if fail_total > 0 else "WARN" if (grouped_warn_count > 0 or has_unverified) else "PASS"
    min_clr_out = round(min_clearance_mm, 5) if min_clearance_mm is not None else None
    min_scope = "within_candidate_search_radius"
    if status == "PASS":
        msg = (
            f"已核查 {len(primitives)} 个有效网络铜图元（{len(checked_pairs)} 对近邻异网候选），"
            + (
                f"无跨网短路，候选搜索半径 {CROSS_NET_CLEARANCE_WARN_MM:.3f} mm 内最小异网净铜距 {min_clearance_mm:.4f} mm（≥ 5 mil）"
                if min_clearance_mm is not None
                else f"候选搜索半径 {CROSS_NET_CLEARANCE_WARN_MM:.3f} mm 内无近邻异网铜图元冲突"
            )
        )
        findings.append(
            {
                "code": "CROSS_NET_CLEARANCE_OK",
                "severity": "info",
                "message": msg,
                "evidence": {
                    "checked_primitives": len(primitives),
                    "checked_pairs": len(checked_pairs),
                    "min_clearance_mm": min_clr_out,
                    "min_checked_clearance_mm": min_clr_out,
                    "min_clearance_scope": min_scope,
                    "candidate_search_radius_mm": CROSS_NET_CLEARANCE_WARN_MM,
                    "skipped_approx_pads": len(approx_pads),
                    "unknown_span_via_count": len(unknown_span_vias),
                    "unverified_arc_count": len(unverified_arc_entries),
                },
            }
        )

    return {
        "rule_id": "DFM-05",
        "code": "CROSS_NET_CLEARANCE",
        "title": "跨网短路与最小铜距检查",
        "status": status,
        "short_count": short_count,
        "clearance_fail_count": clearance_fail_count,
        "clearance_warn_count": grouped_warn_count,
        "raw_fail_pair_count": raw_fail_pair_count,
        "raw_warn_pair_count": raw_warn_pair_count,
        "grouped_warn_count": grouped_warn_count,
        "checked_primitives": len(primitives),
        "checked_pairs": len(checked_pairs),
        "skipped_approx_pads": len(approx_pads),
        "unknown_span_via_count": len(unknown_span_vias),
        "unverified_arc_count": len(unverified_arc_entries),
        "dynamic_uncovered_checks": dynamic_uncovered,
        "min_clearance_mm": min_clr_out,
        "min_checked_clearance_mm": min_clr_out,
        "min_clearance_scope": min_scope,
        "candidate_search_radius_mm": CROSS_NET_CLEARANCE_WARN_MM,
        "findings": findings,
    }


def check_pcb_dfm(
    board_inspection: dict[str, Any],
    order_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all 5 deterministic physical/manufacturing DFM checks on an inspected board."""
    order = validate_order_config(order_config)
    pgeom = board_inspection.get("pcb_geometry") or {}
    outline_segments = pgeom.get("outline_segments") or []
    pads = pgeom.get("pad_geometries") or []
    pad_net_pins = pgeom.get("pad_net_pins") or []
    vias = pgeom.get("via_geometries") or []
    tracks_by_net = pgeom.get("tracks_by_net") or {}
    pours_by_net = pgeom.get("pours_by_net") or {}
    unverified_arcs = pgeom.get("unverified_arcs") or []
    copper_stack_order = pgeom.get("copper_stack_order") or None
    netlist = board_inspection.get("netlist") or {}

    copper_stack = _infer_copper_stack(copper_stack_order, pads, tracks_by_net, pours_by_net)
    outline_info = _analyze_outline_graph(outline_segments, snap_tol_mm=OUTLINE_SNAP_TOL_MM)
    dfm01 = _check_dfm_01_edge_clearance(
        outline_info,
        pads,
        vias,
        tracks_by_net=tracks_by_net,
        unverified_arcs=unverified_arcs,
    )
    dfm02 = _check_dfm_02_outline(outline_info)
    dfm03, power_reports = _check_dfm_03_power_ampacity(tracks_by_net, order, pours_by_net=pours_by_net)
    dfm04 = _check_dfm_04_connectivity(
        netlist,
        pads,
        vias,
        tracks_by_net,
        pours_by_net,
        pad_net_pins=pad_net_pins,
        copper_stack_order=copper_stack,
        unverified_arcs=unverified_arcs,
        outline_info=outline_info,
    )
    dfm05 = _check_dfm_05_cross_net_clearance(
        pads, vias, tracks_by_net, copper_stack, unverified_arcs=unverified_arcs
    )

    checks = [dfm01, dfm02, dfm03, dfm04, dfm05]
    pass_count = sum(1 for c in checks if c["status"] == "PASS")
    warn_count = sum(1 for c in checks if c["status"] == "WARN")
    fail_count = sum(1 for c in checks if c["status"] == "FAIL")

    overall_status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"

    uncovered_merged: list[str] = list(UNCOVERED_CHECKS)
    for tok in [
        *dfm01.get("dynamic_uncovered_checks", []),
        *dfm04.get("dynamic_uncovered_checks", []),
        *dfm05.get("dynamic_uncovered_checks", []),
    ]:
        if tok not in uncovered_merged:
            uncovered_merged.append(tok)

    dfm04_ug = dfm04.get("unverified_geometry") or {}
    geometry_coverage_complete = bool(
        dfm01.get("unverified_track_edge_count", 0) == 0
        and dfm04_ug.get("geometry_coverage_complete", True)
        and dfm05["skipped_approx_pads"] == 0
        and dfm05["unknown_span_via_count"] == 0
        and dfm05["unverified_arc_count"] == 0
    )

    return {
        "status": overall_status,
        "uncovered_checks": uncovered_merged,
        "requires_native_drc": True,
        "coverage_notice": NATIVE_DRC_REQUIRED_NOTICE,
        "geometry_coverage_complete": geometry_coverage_complete,
        "unverified_geometry": {
            "geometry_coverage_complete": geometry_coverage_complete,
            "unknown_pour_count": dfm04_ug.get("unknown_pour_count", 0),
            "unknown_via_count": max(dfm04_ug.get("unknown_via_count", 0), dfm05["unknown_span_via_count"]),
            "unverified_arc_count": max(
                dfm01.get("unverified_arc_count", 0),
                dfm04_ug.get("unknown_arc_count", 0),
                dfm05["unverified_arc_count"],
            ),
            "unverified_track_edge_count": dfm01.get("unverified_track_edge_count", 0),
            "skipped_approx_pads": dfm05["skipped_approx_pads"],
            "items": dfm04_ug.get("items", []),
        },
        "summary": {
            "pass_count": pass_count,
            "warn_count": warn_count,
            "fail_count": fail_count,
            "checked_pads": len(pads),
            "checked_vias": len(vias),
            "checked_tracks": dfm01.get("checked_tracks", 0),
            "checked_power_nets": len(power_reports),
            "routed_net_count": dfm04["routed_net_count"],
            "total_net_count": dfm04["total_net_count"],
            "outline_loop_count": outline_info["loop_count"],
            "min_edge_clearance_mm": dfm01.get("min_clearance_mm"),
            "cross_net_short_count": dfm05["short_count"],
            "cross_net_clearance_fail_count": dfm05["clearance_fail_count"],
            "cross_net_clearance_warn_count": dfm05["clearance_warn_count"],
            "raw_warn_pair_count": dfm05["raw_warn_pair_count"],
            "grouped_warn_count": dfm05["grouped_warn_count"],
            "raw_fail_pair_count": dfm05["raw_fail_pair_count"],
            "checked_cross_net_pairs": dfm05["checked_pairs"],
            "min_cross_net_clearance_mm": dfm05.get("min_clearance_mm"),
            "min_cross_net_clearance_scope": dfm05.get("min_clearance_scope"),
            "skipped_approx_pads": dfm05["skipped_approx_pads"],
            "unknown_span_via_count": dfm05["unknown_span_via_count"],
            "unverified_arc_count": dfm05["unverified_arc_count"],
            "geometry_coverage_complete": geometry_coverage_complete,
        },
        "checks": checks,
    }
