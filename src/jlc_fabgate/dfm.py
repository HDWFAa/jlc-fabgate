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

from .parser import THROUGH_VIA_TYPES, _is_finite_num, _parse_optional_layer_id, _segments_intersect_2d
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
        has_neg = (o1 < -1e-12) or (o2 < -1e-12) or (o3 < -1e-12)
        has_pos = (o1 > 1e-12) or (o2 > 1e-12) or (o3 > 1e-12)
        return not (has_neg and has_pos)

    d = (float(pad_b["cx_mm"]) - float(pad_a["cx_mm"]), float(pad_b["cy_mm"]) - float(pad_a["cy_mm"]))
    if math.hypot(d[0], d[1]) <= 1e-12:
        d = (1.0, 0.0)
    simplex: list[tuple[float, float]] = [support(d[0], d[1])]
    d = (-simplex[0][0], -simplex[0][1])

    for _ in range(48):
        dlen = math.hypot(d[0], d[1])
        if dlen <= 1e-12:
            return 0.0
        p = support(d[0], d[1])
        if p[0] * d[0] + p[1] * d[1] <= simplex[0][0] * d[0] + simplex[0][1] * d[1] + 1e-10:
            # Converged: closest point to origin lies on current simplex.
            if len(simplex) == 1:
                return math.hypot(simplex[0][0], simplex[0][1])
            cx, cy, _ = closest_to_origin_on_seg(simplex[0], simplex[1])
            return math.hypot(cx, cy)
        simplex.append(p)
        if len(simplex) == 2:
            a, b = simplex[0], simplex[1]
            cx, cy, t = closest_to_origin_on_seg(a, b)
            if math.hypot(cx, cy) <= 1e-12:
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


def _check_dfm_01_edge_clearance(
    outline_info: dict[str, Any],
    pads: list[dict[str, Any]],
    vias: list[dict[str, Any]],
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    all_segs = outline_info["all_segments"]
    closed_segs = outline_info["closed_segments"]

    if not all_segs:
        findings.append(
            {
                "code": "EDGE_CLEARANCE_NO_OUTLINE",
                "severity": "fail",
                "message": "缺少板框轮廓，无法计算焊盘/过孔距板边安全距",
                "evidence": None,
            }
        )
        return {
            "rule_id": "DFM-01",
            "code": "EDGE_CLEARANCE",
            "title": "板边安全距与器件越界",
            "status": "FAIL",
            "findings": findings,
        }

    # Only run point-in-polygon when the outline contains at least one closed loop.
    can_test_inside = len(closed_segs) > 0
    outline_verts: set[tuple[float, float]] = set()
    for x1, y1, x2, y2 in all_segs:
        outline_verts.add((x1, y1))
        outline_verts.add((x2, y2))
    min_clearance_mm: float | None = None
    fail_count = 0
    warn_count = 0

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

    status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"
    if status == "PASS":
        findings.append(
            {
                "code": "EDGE_CLEARANCE_OK",
                "severity": "info",
                "message": (
                    f"全部 {len(pads)} 个焊盘与 {len(vias)} 个过孔均位于板框内，"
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
) -> dict[str, Any]:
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

    for net in all_nets:
        geom_pads = pads_by_net.get(net, [])
        geom_pin_ids = {p["pin_id"] for p in geom_pads}
        expected_pin_ids = expected_pins_by_net.get(net, set())
        missing_pin_ids = sorted(expected_pin_ids - geom_pin_ids)
        unique_pin_ids = sorted(geom_pin_ids | expected_pin_ids)
        tracks = tracks_by_net.get(net, [])
        net_vias = vias_by_net.get(net, [])
        pours = pours_by_net.get(net, [])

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

        # Partition copper pours into geometrically verifiable solid regions (even-odd multi-ring)
        # vs unknown/ambiguous pours; include thermal-relief / border-wrap stroke spokes belonging
        # to valid live `POURED` records as copper segments on that layer.
        known_pours: list[dict[str, Any]] = []
        unknown_pours: list[dict[str, Any]] = []
        pour_spoke_tracks: list[dict[str, Any]] = []
        for pour in pours:
            layer_id = int(pour.get("layer_id") or 0)
            if layer_id <= 0 or pour.get("geometry_status") != "polygon":
                unknown_pours.append(pour)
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
                    compiled = _compile_pour_region(layer_id, parsed_rings)
                    if compiled is not None:
                        known_pours.append(compiled)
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

        effective_tracks = [*tracks, *pour_spoke_tracks] if pour_spoke_tracks else tracks
        via_spans: list[tuple[bool, set[int]]] = [_resolve_via_layers(v, copper_stack) for v in net_vias]
        unknown_span_vias = [net_vias[i] for i, (ok, _) in enumerate(via_spans) if not ok]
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
                    if _pad_to_segment_dist(pad, t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"]) <= tol:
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
        elif not tracks and not pours and not net_vias:
            findings.append(
                {
                    "code": "UNROUTED_NET",
                    "severity": "fail",
                    "target": net,
                    "message": f"网络 '{net}' 连接 {len(unique_pin_ids)} 个焊盘（{', '.join(unique_pin_ids[:8])}），但未检测到任何铜走线、过孔或同名铺铜（飞线未连）",
                    "evidence": {"net": net, "pins": unique_pin_ids},
                }
            )
        else:
            findings.append(
                {
                    "code": "DISCONNECTED_NET_ISLANDS",
                    "severity": "fail",
                    "target": net,
                    "message": (
                        f"网络 '{net}' 存在 {len(groups)} 个未连通的焊盘簇（疑似断路/遗漏飞线）："
                        + " | ".join(",".join(g) for g in groups)
                    ),
                    "evidence": {"net": net, "islands": groups},
                }
            )

    status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"
    if status == "PASS":
        findings.append(
            {
                "code": "ROUTING_CONNECTIVITY_OK",
                "severity": "info",
                "message": f"全部 {routed_count} 条多焊盘网络已连通，无未布线或单端悬空网络",
                "evidence": {"routed_nets": routed_count, "total_nets": len(all_nets)},
            }
        )

    return {
        "rule_id": "DFM-04",
        "code": "ROUTING_CONNECTIVITY",
        "title": "电气连通性与未布线/悬空核查",
        "status": status,
        "routed_net_count": routed_count,
        "total_net_count": len(all_nets),
        "findings": findings,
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
) -> dict[str, Any]:
    """Check same-layer different-net copper shorts and minimum clearances (DFM-05)."""
    primitives: list[dict[str, Any]] = []
    skipped_approx_pads = 0

    for pad in pads:
        net = str(pad.get("net") or "").strip()
        if not net:
            continue
        p_layers = _pad_copper_layers(pad, copper_stack)
        if not p_layers:
            continue
        if pad.get("geometry_approx") == "rotated_rect_bbox_conservative":
            skipped_approx_pads += 1
            continue
        kind = _pad_shape_kind(pad)
        cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
        bbox = _pad_aabb_mm(pad)
        base = {
            "kind": "pad",
            "id": str(pad.get("pin_id") or pad.get("designator") or "?"),
            "net": net,
            "layers": frozenset(p_layers),
            "cx_mm": cx,
            "cy_mm": cy,
            "bbox": bbox,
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
        if not span_ok or not v_layers:
            continue
        cx, cy = float(via["cx_mm"]), float(via["cy_mm"])
        r = max(0.0, float(via.get("outer_diameter_mm") or 0.0) / 2.0)
        primitives.append(
            {
                "kind": "via",
                "id": f"VIA:{via.get('id', '?')}",
                "net": net,
                "layers": frozenset(v_layers),
                "cx_mm": cx,
                "cy_mm": cy,
                "bbox": (cx - r, cy - r, cx + r, cy + r),
                "shape": "circle",
                "cx": cx,
                "cy": cy,
                "r": r,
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
            primitives.append(
                {
                    "kind": "track",
                    "id": tid,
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
                }
            )

    # Expand both primitives by half the warn threshold (+ tiny rounding guard) so any pair
    # within `CROSS_NET_CLEARANCE_WARN_MM` is guaranteed to share at least one spatial hash cell.
    cell_margin = CROSS_NET_CLEARANCE_WARN_MM * 0.5 + 1e-4
    grids_by_layer: dict[int, dict[tuple[int, int], list[int]]] = {}
    checked_pairs: set[tuple[int, int]] = set()
    findings: list[dict[str, Any]] = []
    short_count = 0
    clearance_fail_count = 0
    clearance_warn_count = 0
    min_clearance_mm: float | None = None

    for i, prim_i in enumerate(primitives):
        cells = _cells_for_primitive(prim_i, cell_margin, cell_size_mm)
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
                        if not _aabb_overlaps(prim_j["bbox"], bb_i, tol=CROSS_NET_CLEARANCE_WARN_MM):
                            continue
                        dist = _prim_copper_clearance_mm(prim_j, prim_i)
                        if min_clearance_mm is None or dist < min_clearance_mm:
                            min_clearance_mm = dist
                        if dist >= CROSS_NET_CLEARANCE_WARN_MM - EPS:
                            continue
                        shared = sorted(prim_j["layers"] & prim_i["layers"])
                        layer_rep = shared[0] if shared else lid
                        item_a = {
                            "kind": prim_j["kind"],
                            "id": prim_j["id"],
                            "net": prim_j["net"],
                            "cx_mm": round(prim_j["cx_mm"], 5),
                            "cy_mm": round(prim_j["cy_mm"], 5),
                        }
                        item_b = {
                            "kind": prim_i["kind"],
                            "id": prim_i["id"],
                            "net": prim_i["net"],
                            "cx_mm": round(prim_i["cx_mm"], 5),
                            "cy_mm": round(prim_i["cy_mm"], 5),
                        }
                        if dist <= CROSS_NET_SHORT_TOL_MM + 1e-9:
                            short_count += 1
                            code = "CROSS_NET_SHORT"
                            severity = "fail"
                            threshold = CROSS_NET_SHORT_TOL_MM
                            msg = (
                                f"层 L{layer_rep} 跨网短路：{item_a['kind']} {item_a['id']}（网络 {item_a['net']}）"
                                f"与 {item_b['kind']} {item_b['id']}（网络 {item_b['net']}）"
                                f"净铜距仅 {dist:.4f} mm（≤ {CROSS_NET_SHORT_TOL_MM:.3f} mm）"
                            )
                        elif dist < CROSS_NET_CLEARANCE_FAIL_MM - EPS:
                            clearance_fail_count += 1
                            code = "CROSS_NET_CLEARANCE_FAIL"
                            severity = "fail"
                            threshold = CROSS_NET_CLEARANCE_FAIL_MM
                            msg = (
                                f"层 L{layer_rep} 异网铜距不足：{item_a['kind']} {item_a['id']}（网络 {item_a['net']}）"
                                f"与 {item_b['kind']} {item_b['id']}（网络 {item_b['net']}）"
                                f"净铜距 {dist:.4f} mm（低于 {CROSS_NET_CLEARANCE_FAIL_MM:.4f} mm / 3.5 mil 红线）"
                            )
                        else:
                            clearance_warn_count += 1
                            code = "CROSS_NET_CLEARANCE_WARN"
                            severity = "warn"
                            threshold = CROSS_NET_CLEARANCE_WARN_MM
                            msg = (
                                f"层 L{layer_rep} 异网铜距偏紧：{item_a['kind']} {item_a['id']}（网络 {item_a['net']}）"
                                f"与 {item_b['kind']} {item_b['id']}（网络 {item_b['net']}）"
                                f"净铜距 {dist:.4f} mm（处于 3.5–5.0 mil 警戒区，建议核对制程能力与加价）"
                            )
                        findings.append(
                            {
                                "code": code,
                                "severity": severity,
                                "target": f"{item_a['net']}<->{item_b['net']}",
                                "layer_id": layer_rep,
                                "clearance_mm": round(dist, 5),
                                "message": msg,
                                "evidence": {
                                    "layer_id": layer_rep,
                                    "shared_layers": shared,
                                    "clearance_mm": round(dist, 5),
                                    "threshold_mm": threshold,
                                    "item_a": item_a,
                                    "item_b": item_b,
                                },
                            }
                        )
                    bucket.append(i)
                else:
                    grid[cell] = [i]

    # Deterministic ordering: worst severity & smallest clearance first, then layer & ids.
    sev_order = {"fail": 0, "warn": 1, "info": 2}
    findings.sort(
        key=lambda f: (
            sev_order.get(f["severity"], 9),
            f["clearance_mm"],
            f["layer_id"],
            f["evidence"]["item_a"]["net"],
            f["evidence"]["item_b"]["net"],
            f["evidence"]["item_a"]["id"],
            f["evidence"]["item_b"]["id"],
        )
    )

    fail_total = short_count + clearance_fail_count
    status = "FAIL" if fail_total > 0 else "WARN" if clearance_warn_count > 0 else "PASS"
    if status == "PASS":
        msg = (
            f"已核查 {len(primitives)} 个有效网络铜图元（{len(checked_pairs)} 对近邻异网候选），"
            + (
                f"无跨网短路，最小异网净铜距 {min_clearance_mm:.4f} mm（≥ {CROSS_NET_CLEARANCE_WARN_MM:.3f} mm / 5 mil）"
                if min_clearance_mm is not None
                else "无近邻异网铜图元冲突"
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
                    "min_clearance_mm": round(min_clearance_mm, 5) if min_clearance_mm is not None else None,
                    "skipped_approx_pads": skipped_approx_pads,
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
        "clearance_warn_count": clearance_warn_count,
        "checked_primitives": len(primitives),
        "checked_pairs": len(checked_pairs),
        "skipped_approx_pads": skipped_approx_pads,
        "min_clearance_mm": round(min_clearance_mm, 5) if min_clearance_mm is not None else None,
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
    copper_stack_order = pgeom.get("copper_stack_order") or None
    netlist = board_inspection.get("netlist") or {}

    copper_stack = _infer_copper_stack(copper_stack_order, pads, tracks_by_net, pours_by_net)
    outline_info = _analyze_outline_graph(outline_segments, snap_tol_mm=OUTLINE_SNAP_TOL_MM)
    dfm01 = _check_dfm_01_edge_clearance(outline_info, pads, vias)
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
    )
    dfm05 = _check_dfm_05_cross_net_clearance(pads, vias, tracks_by_net, copper_stack)

    checks = [dfm01, dfm02, dfm03, dfm04, dfm05]
    pass_count = sum(1 for c in checks if c["status"] == "PASS")
    warn_count = sum(1 for c in checks if c["status"] == "WARN")
    fail_count = sum(1 for c in checks if c["status"] == "FAIL")

    overall_status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"

    return {
        "status": overall_status,
        "uncovered_checks": list(UNCOVERED_CHECKS),
        "requires_native_drc": True,
        "coverage_notice": NATIVE_DRC_REQUIRED_NOTICE,
        "summary": {
            "pass_count": pass_count,
            "warn_count": warn_count,
            "fail_count": fail_count,
            "checked_pads": len(pads),
            "checked_vias": len(vias),
            "checked_power_nets": len(power_reports),
            "routed_net_count": dfm04["routed_net_count"],
            "total_net_count": dfm04["total_net_count"],
            "outline_loop_count": outline_info["loop_count"],
            "min_edge_clearance_mm": dfm01.get("min_clearance_mm"),
            "cross_net_short_count": dfm05["short_count"],
            "cross_net_clearance_fail_count": dfm05["clearance_fail_count"],
            "cross_net_clearance_warn_count": dfm05["clearance_warn_count"],
            "checked_cross_net_pairs": dfm05["checked_pairs"],
            "min_cross_net_clearance_mm": dfm05.get("min_clearance_mm"),
        },
        "checks": checks,
    }
