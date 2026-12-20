"""Pure-stdlib PCB physical & manufacturing DFM geometry checker (Stage 7 / v4.0).

Four deterministic rules with zero third-party dependencies:
- DFM-01 `EDGE_CLEARANCE`: pad/via copper-to-board-edge clearance & out-of-board check
- DFM-02 `OUTLINE_INTEGRITY`: Layer 11 outline closure & multi-loop check (0.05 mm snap tolerance)
- DFM-03 `POWER_TRACE_AMPACITY`: power-net minimum trace width & IPC-2221 ΔT=10°C/20°C ampacity
- DFM-04 `ROUTING_CONNECTIVITY`: floating single-pad nets, unrouted nets & Union-Find island check
"""

from __future__ import annotations

import math
import re
from typing import Any

OUTLINE_SNAP_TOL_MM = 0.05
EDGE_FAIL_MM = 0.30
EDGE_WARN_MM = 0.50
POWER_WARN_MIN_MIL = 10.0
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


def _on_segment(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> bool:
    return (
        min(ax, bx) - 1e-9 <= px <= max(ax, bx) + 1e-9
        and min(ay, by) - 1e-9 <= py <= max(ay, by) + 1e-9
    )


def _segments_intersect(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> bool:
    o1 = _orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient(bx1, by1, bx2, by2, ax2, ay2)

    if ((o1 > 1e-12 and o2 < -1e-12) or (o1 < -1e-12 and o2 > 1e-12)) and (
        (o3 > 1e-12 and o4 < -1e-12) or (o3 < -1e-12 and o4 > 1e-12)
    ):
        return True
    if abs(o1) <= 1e-12 and _on_segment(ax1, ay1, ax2, ay2, bx1, by1):
        return True
    if abs(o2) <= 1e-12 and _on_segment(ax1, ay1, ax2, ay2, bx2, by2):
        return True
    if abs(o3) <= 1e-12 and _on_segment(bx1, by1, bx2, by2, ax1, ay1):
        return True
    if abs(o4) <= 1e-12 and _on_segment(bx1, by1, bx2, by2, ax2, ay2):
        return True
    return False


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
    """Cluster outline endpoints with `snap_tol_mm` tolerance and evaluate closure & loop count."""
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

    for seg_idx, (x1, y1, x2, y2) in enumerate(valid):
        u = cluster_ids[uf.find(seg_idx * 2)]
        v = cluster_ids[uf.find(seg_idx * 2 + 1)]
        if u == v:
            continue
        degree[u] += 1
        degree[v] += 1
        comp_uf.union(u, v)
        vert_edges.setdefault(u, []).append((x1, y1, x2, y2))

    # Group vertices by connected component.
    comps: dict[int, list[int]] = {}
    for v in range(n_verts):
        if degree[v] > 0:
            comps.setdefault(comp_uf.find(v), []).append(v)

    open_endpoints: list[dict[str, Any]] = []
    for v in range(n_verts):
        if degree[v] % 2 != 0 or degree[v] == 1:
            cx, cy = cluster_centers[v]
            open_endpoints.append({"x_mm": round(cx, 3), "y_mm": round(cy, 3), "degree": degree[v]})

    closed_loop_count = 0
    closed_segments: list[tuple[float, float, float, float]] = []
    for vs in comps.values():
        if all(degree[v] >= 2 and degree[v] % 2 == 0 for v in vs):
            closed_loop_count += 1
            for v in vs:
                closed_segments.extend(vert_edges.get(v, ()))

    is_closed = len(open_endpoints) == 0 and closed_loop_count >= 1
    return {
        "segment_count": len(valid),
        "is_closed": is_closed,
        "loop_count": closed_loop_count,
        "open_endpoints": open_endpoints,
        "closed_segments": closed_segments,
        "all_segments": valid,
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
    min_clearance_mm: float | None = None
    fail_count = 0
    warn_count = 0

    def record_issue(target: str, scope_kind: str, dist_mm: float, outside: bool, cx: float, cy: float) -> None:
        nonlocal fail_count, warn_count, min_clearance_mm
        eff = -abs(dist_mm) if outside else dist_mm
        if min_clearance_mm is None or eff < min_clearance_mm:
            min_clearance_mm = eff
        if outside:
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
        outside = False
        if pad.get("shape") == "circle" and pad.get("radius_mm"):
            r = float(pad["radius_mm"])
            center_d = min(_point_to_segment_dist(cx, cy, *seg) for seg in all_segs)
            if can_test_inside and not _point_in_segments_even_odd(cx, cy, closed_segs):
                outside = True
            edge_d = center_d - r
            if edge_d < 0:
                outside = True
        else:
            # Non-circular pads (including unequal-axis ELLIPSE/OVAL) use the rotated rectangular
            # bounding box as a conservative approximation (edge distance is <= exact ellipse distance).
            corners = _pad_corners_mm(pad)
            if can_test_inside:
                if not _point_in_segments_even_odd(cx, cy, closed_segs):
                    outside = True
                elif any(not _point_in_segments_even_odd(kx, ky, closed_segs) for kx, ky in corners):
                    outside = True
            edge_d = float("inf")
            for i in range(4):
                p1, p2 = corners[i], corners[(i + 1) % 4]
                for seg in all_segs:
                    d = _segment_to_segment_dist(p1[0], p1[1], p2[0], p2[1], seg[0], seg[1], seg[2], seg[3])
                    if d < edge_d:
                        edge_d = d
            if edge_d == float("inf"):
                edge_d = 0.0
        record_issue(target, "焊盘", edge_d, outside, cx, cy)

    for via in vias:
        cx, cy = float(via["cx_mm"]), float(via["cy_mm"])
        r = float(via.get("outer_diameter_mm") or 0.0) / 2.0
        target = f"VIA:{via.get('id', '?')}"
        center_d = min(_point_to_segment_dist(cx, cy, *seg) for seg in all_segs)
        outside = can_test_inside and not _point_in_segments_even_odd(cx, cy, closed_segs)
        edge_d = center_d - r
        if edge_d < 0:
            outside = True
        record_issue(target, "过孔", edge_d, outside, cx, cy)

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
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rail_currents: dict[str, float] = {
        str(k).strip(): float(v) for k, v in (order_config.get("rail_currents_a") or {}).items() if v is not None
    }
    outer_oz = float(order_config.get("outer_copper_oz", 1.0) or 1.0)
    inner_oz = float(order_config.get("inner_copper_oz", 0.5) or 0.5)
    outer_mil = outer_oz * 1.37
    inner_mil = inner_oz * 1.37

    rail_currents_upper = {k.upper(): v for k, v in rail_currents.items()}
    findings: list[dict[str, Any]] = []
    net_reports: list[dict[str, Any]] = []
    fail_count = 0
    warn_count = 0

    for net in sorted(tracks_by_net):
        if not net:
            continue
        is_declared = net in rail_currents or net.upper() in rail_currents_upper
        if not is_declared and not POWER_NET_RE.match(net):
            continue
        segs = [s for s in tracks_by_net[net] if float(s.get("width_mil") or 0.0) > 0]
        if not segs:
            continue

        # Identify the segment with the lowest ΔT=20°C ampacity (handles mixed outer/inner layers).
        worst_seg = None
        worst_i20 = float("inf")
        worst_i10 = 0.0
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

        assert worst_seg is not None
        s, is_outer, t_mil, w_mil = worst_seg
        target_a = rail_currents.get(net, rail_currents_upper.get(net.upper()))
        report = {
            "net": net,
            "layer_id": s["layer_id"],
            "layer_zone": "outer" if is_outer else "inner",
            "copper_thickness_mil": round(t_mil, 3),
            "min_width_mil": round(w_mil, 3),
            "max_current_dt10_a": round(worst_i10, 3),
            "max_current_dt20_a": round(worst_i20, 3),
            "declared_current_a": target_a,
            "coord_mm": [round(s["x1_mm"], 2), round(s["y1_mm"], 2), round(s["x2_mm"], 2), round(s["y2_mm"], 2)],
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
                        f"电源网络 {net} 最窄走线仅 {w_mil:.2f} mil（{'外层' if is_outer else '内层'} {t_mil:.3f} mil），"
                        f"IPC-2221 ΔT=20°C 上限约 {worst_i20:.2f} A（ΔT=10°C 约 {worst_i10:.2f} A），"
                        f"低于声明目标电流 {target_a:.2f} A（坐标 ({s['x1_mm']:.2f}, {s['y1_mm']:.2f}) → ({s['x2_mm']:.2f}, {s['y2_mm']:.2f}) mm）"
                    ),
                    "evidence": report,
                }
            )
        elif w_mil < POWER_WARN_MIN_MIL - EPS:
            warn_count += 1
            findings.append(
                {
                    "code": "POWER_TRACE_NARROW_LT_10MIL",
                    "severity": "warn",
                    "target": net,
                    "message": (
                        f"电源网络 {net} 最窄处 {w_mil:.2f} mil < {POWER_WARN_MIN_MIL:.0f} mil，"
                        f"估算安全载流上限：ΔT=10°C 约 {worst_i10:.2f} A / ΔT=20°C 约 {worst_i20:.2f} A"
                        f"（坐标 ({s['x1_mm']:.2f}, {s['y1_mm']:.2f}) → ({s['x2_mm']:.2f}, {s['y2_mm']:.2f}) mm）"
                    ),
                    "evidence": report,
                }
            )

    status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"
    if status == "PASS":
        findings.append(
            {
                "code": "POWER_TRACE_AMPACITY_OK",
                "severity": "info",
                "message": (
                    f"共核查 {len(net_reports)} 条电源走线网络，最窄线宽均 ≥ {POWER_WARN_MIN_MIL:.0f} mil 且满足声明载流"
                    if net_reports
                    else "未检测到独立电源铜走线（可能全部由铺铜承载或无电源网）"
                ),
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


def _pad_touches_polygon(pad: dict[str, Any], poly: list[tuple[float, float]], tol: float = 0.05) -> bool:
    cx, cy = float(pad["cx_mm"]), float(pad["cy_mm"])
    if pad.get("shape") == "circle" and pad.get("radius_mm"):
        r = float(pad["radius_mm"])
        return _point_in_polygon_or_on_edge(cx, cy, poly, tol=r + tol)
    corners = _pad_corners_mm(pad)
    if _point_in_polygon_or_on_edge(cx, cy, poly, tol=tol):
        return True
    for kx, ky in corners:
        if _point_in_polygon_or_on_edge(kx, ky, poly, tol=tol):
            return True
    for i in range(4):
        p1, p2 = corners[i], corners[(i + 1) % 4]
        if _segment_touches_polygon(p1[0], p1[1], p2[0], p2[1], poly, tol=tol):
            return True
    return False


def _poly_bbox(poly: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return min(xs), min(ys), max(xs), max(ys)


def _polygon_touches_polygon(
    poly_a: list[tuple[float, float]],
    bbox_a: tuple[float, float, float, float],
    poly_b: list[tuple[float, float]],
    bbox_b: tuple[float, float, float, float],
    tol: float = 0.05,
) -> bool:
    if (
        bbox_a[2] + tol < bbox_b[0]
        or bbox_b[2] + tol < bbox_a[0]
        or bbox_a[3] + tol < bbox_b[1]
        or bbox_b[3] + tol < bbox_a[1]
    ):
        return False
    if any(_point_in_polygon_or_on_edge(px, py, poly_b, tol=tol) for px, py in poly_a):
        return True
    if any(_point_in_polygon_or_on_edge(px, py, poly_a, tol=tol) for px, py in poly_b):
        return True
    na, nb = len(poly_a), len(poly_b)
    for i in range(na):
        ax1, ay1 = poly_a[i]
        ax2, ay2 = poly_a[(i + 1) % na]
        for j in range(nb):
            bx1, by1 = poly_b[j]
            bx2, by2 = poly_b[(j + 1) % nb]
            if _segment_to_segment_dist(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2) <= tol:
                return True
    return False


def _check_dfm_04_connectivity(
    netlist: dict[str, list[dict[str, str]]],
    pads: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    tracks_by_net: dict[str, list[dict[str, Any]]],
    pours_by_net: dict[str, list[dict[str, Any]]],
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

    all_nets = sorted({n for n in netlist if n} | set(pads_by_net.keys()))
    findings: list[dict[str, Any]] = []
    fail_count = 0
    warn_count = 0
    routed_count = 0

    for net in all_nets:
        geom_pads = pads_by_net.get(net, [])
        # Fall back to netlist pin IDs if geometry pads were absent.
        unique_pin_ids = sorted(
            {p["pin_id"] for p in geom_pads}
            if geom_pads
            else {f"{p['designator']}.{p['pin_number']}" for p in netlist.get(net, [])}
        )
        tracks = tracks_by_net.get(net, [])
        net_vias = vias_by_net.get(net, [])
        pours = pours_by_net.get(net, [])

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

        if not tracks and not pours:
            fail_count += 1
            findings.append(
                {
                    "code": "UNROUTED_NET",
                    "severity": "fail",
                    "target": net,
                    "message": f"网络 '{net}' 连接 {len(unique_pin_ids)} 个焊盘（{', '.join(unique_pin_ids[:8])}），但未检测到任何铜走线或同名铺铜（飞线未连）",
                    "evidence": {"net": net, "pins": unique_pin_ids},
                }
            )
            continue

        # Partition copper pours into geometrically verifiable solid polygons vs unknown/ambiguous pours.
        known_pours: list[tuple[int, list[tuple[float, float]], tuple[float, float, float, float]]] = []
        unknown_pours: list[dict[str, Any]] = []
        for pour in pours:
            layer_id = int(pour.get("layer_id") or 0)
            polys = pour.get("polygons_mm") if pour.get("geometry_status") == "polygon" else None
            if layer_id > 0 and isinstance(polys, list) and polys:
                added = False
                for raw_poly in polys:
                    if isinstance(raw_poly, list) and len(raw_poly) >= 3:
                        poly = [(float(pt[0]), float(pt[1])) for pt in raw_poly]
                        known_pours.append((layer_id, poly, _poly_bbox(poly)))
                        added = True
                if not added:
                    unknown_pours.append(pour)
            else:
                unknown_pours.append(pour)

        if not geom_pads:
            if unknown_pours or (pours and not tracks):
                fail_count += 1
                findings.append(
                    {
                        "code": "POUR_GEOMETRY_UNKNOWN",
                        "severity": "fail",
                        "target": net,
                        "message": f"网络 '{net}' 缺少焊盘几何且存在不可验证的铺铜轮廓，无法确定连通性（禁止自动放行）",
                        "evidence": {"net": net, "unknown_pour_count": len(unknown_pours) or len(pours)},
                    }
                )
            else:
                routed_count += 1
            continue

        # Union-Find across pads, tracks, vias, and layer-scoped verifiable solid pours for this net.
        n_pads = len(geom_pads)
        n_tracks = len(tracks)
        n_vias = len(net_vias)
        n_pours = len(known_pours)
        uf = _UnionFind(n_pads + n_tracks + n_vias + n_pours)
        t_off = n_pads
        v_off = n_pads + n_tracks
        p_off = n_pads + n_tracks + n_vias

        # Track <-> Track (same layer)
        for i in range(n_tracks):
            ti = tracks[i]
            li = int(ti["layer_id"])
            tol_i = max(float(ti.get("width_mm") or 0.0) / 2.0, 0.05)
            for j in range(i + 1, n_tracks):
                tj = tracks[j]
                if int(tj["layer_id"]) != li:
                    continue
                tol_j = max(float(tj.get("width_mm") or 0.0) / 2.0, 0.05)
                d = _segment_to_segment_dist(
                    ti["x1_mm"], ti["y1_mm"], ti["x2_mm"], ti["y2_mm"],
                    tj["x1_mm"], tj["y1_mm"], tj["x2_mm"], tj["y2_mm"],
                )
                if d <= max(tol_i, tol_j, 0.05):
                    uf.union(t_off + i, t_off + j)

        # Track <-> Via (via spans all copper layers)
        for vi, v in enumerate(net_vias):
            vx, vy = float(v["cx_mm"]), float(v["cy_mm"])
            vr = float(v.get("outer_diameter_mm") or 0.0) / 2.0
            for ti_idx, t in enumerate(tracks):
                tw_half = float(t.get("width_mm") or 0.0) / 2.0
                d = _point_to_segment_dist(vx, vy, t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"])
                if d <= vr + tw_half + 0.08:
                    uf.union(v_off + vi, t_off + ti_idx)

        # Pour <-> Pour (same layer only, geometric contact/overlap with 1 um rounding epsilon only)
        for i in range(n_pours):
            li, pi_poly, pi_bbox = known_pours[i]
            for j in range(i + 1, n_pours):
                lj, pj_poly, pj_bbox = known_pours[j]
                if not _layers_compatible(li, lj):
                    continue
                if _polygon_touches_polygon(pi_poly, pi_bbox, pj_poly, pj_bbox, tol=GEOM_TOUCH_TOL_MM):
                    uf.union(p_off + i, p_off + j)

        # Pour <-> Track (same layer) & Pour <-> Via (all copper layers) using exact physical copper radius + 1 um epsilon
        for qi, (ql, q_poly, _) in enumerate(known_pours):
            for ti_idx, t in enumerate(tracks):
                if not _layers_compatible(ql, int(t["layer_id"])):
                    continue
                tol = max(float(t.get("width_mm") or 0.0) / 2.0, 0.0) + GEOM_TOUCH_TOL_MM
                if _segment_touches_polygon(t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"], q_poly, tol=tol):
                    uf.union(p_off + qi, t_off + ti_idx)
            for vi, v in enumerate(net_vias):
                vr = float(v.get("outer_diameter_mm") or 0.0) / 2.0
                if _point_in_polygon_or_on_edge(float(v["cx_mm"]), float(v["cy_mm"]), q_poly, tol=vr + GEOM_TOUCH_TOL_MM):
                    uf.union(p_off + qi, v_off + vi)

        # Pad <-> Track / Via / Pour / Pad
        for pi, pad in enumerate(geom_pads):
            pl = int(pad["layer_id"])
            min_x, min_y = float(pad["min_x_mm"]), float(pad["min_y_mm"])
            max_x, max_y = float(pad["max_x_mm"]), float(pad["max_y_mm"])
            for ti_idx, t in enumerate(tracks):
                if not _layers_compatible(pl, int(t["layer_id"])):
                    continue
                tol = max(float(t.get("width_mm") or 0.0) / 2.0, 0.08) + 0.05
                if _segment_intersects_or_near_aabb(
                    t["x1_mm"], t["y1_mm"], t["x2_mm"], t["y2_mm"], min_x, min_y, max_x, max_y, tol=tol
                ):
                    uf.union(pi, t_off + ti_idx)
            for vi, v in enumerate(net_vias):
                vr = float(v.get("outer_diameter_mm") or 0.0) / 2.0
                if _point_to_aabb_dist(float(v["cx_mm"]), float(v["cy_mm"]), min_x, min_y, max_x, max_y) <= vr + 0.08:
                    uf.union(pi, v_off + vi)
            for qi, (ql, q_poly, _) in enumerate(known_pours):
                if not _layers_compatible(pl, ql):
                    continue
                if _pad_touches_polygon(pad, q_poly, tol=GEOM_TOUCH_TOL_MM):
                    uf.union(pi, p_off + qi)
            for pj in range(pi + 1, n_pads):
                p2 = geom_pads[pj]
                if not _layers_compatible(pl, int(p2["layer_id"])):
                    continue
                # Touching/overlapping copper AABBs
                if (
                    min_x - 0.05 <= float(p2["max_x_mm"])
                    and max_x + 0.05 >= float(p2["min_x_mm"])
                    and min_y - 0.05 <= float(p2["max_y_mm"])
                    and max_y + 0.05 >= float(p2["min_y_mm"])
                ):
                    uf.union(pi, pj)

        # Group pads by connected component root.
        clusters: dict[int, set[str]] = {}
        for pi, pad in enumerate(geom_pads):
            clusters.setdefault(uf.find(pi), set()).add(pad["pin_id"])

        if len(clusters) > 1:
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
        else:
            routed_count += 1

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


def check_pcb_dfm(
    board_inspection: dict[str, Any],
    order_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all 4 deterministic physical/manufacturing DFM checks on an inspected board."""
    order = order_config or {}
    pgeom = board_inspection.get("pcb_geometry") or {}
    outline_segments = pgeom.get("outline_segments") or []
    pads = pgeom.get("pad_geometries") or []
    vias = pgeom.get("via_geometries") or []
    tracks_by_net = pgeom.get("tracks_by_net") or {}
    pours_by_net = pgeom.get("pours_by_net") or {}
    netlist = board_inspection.get("netlist") or {}

    outline_info = _analyze_outline_graph(outline_segments, snap_tol_mm=OUTLINE_SNAP_TOL_MM)
    dfm01 = _check_dfm_01_edge_clearance(outline_info, pads, vias)
    dfm02 = _check_dfm_02_outline(outline_info)
    dfm03, power_reports = _check_dfm_03_power_ampacity(tracks_by_net, order)
    dfm04 = _check_dfm_04_connectivity(netlist, pads, vias, tracks_by_net, pours_by_net)

    checks = [dfm01, dfm02, dfm03, dfm04]
    pass_count = sum(1 for c in checks if c["status"] == "PASS")
    warn_count = sum(1 for c in checks if c["status"] == "WARN")
    fail_count = sum(1 for c in checks if c["status"] == "FAIL")

    overall_status = "FAIL" if fail_count > 0 else "WARN" if warn_count > 0 else "PASS"

    return {
        "status": overall_status,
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
        },
        "checks": checks,
    }
