"""Strictly read-only EasyEDA Pro (.eprj3) folder-project parser (Stage 1 / v0.2).

Implements:
- Safe UTF-8 / UTF-8-SIG / GBK text decoding without modifying source files.
- Line-record parsing (`{outer}||{inner}|`) with exact 1-indexed line error reporting.
- V4 conflict resolution: higher `ticket` wins; on tie, lexicographically larger `client` wins.
- Deletion tombstones (empty inner `""` or `{}`).
- `CANVAS.unit` strict lowercase validation (`mil` / `mm` / `inch`).
- `LAYER_PHYS.thickness` mil & 0.1 mm scale calibration.
- Board outline bbox extraction (POLY R/CIRCLE/L/ARC/CARC/C, LINE, ARC) in mm (<= 0.1 mm).
- Effective copper layer counting & empty inner layer detection.
- Component resolution joining COMPONENT + ATTR + DEVICE + FOOTPRINT + SYMBOL + SCH.
- SMD / THT / DNP / NON_BOM automatic classification, mounting sides, 0201/fine-pitch/BGA/drill/trace checks.
- Pin-to-net graph extraction (PAD_NET + SYMBOL pin names + schematic fallback).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any

from .validation import sanitize_untrusted_text

MIL_TO_MM = 0.0254
VALID_CANVAS_UNITS = {"mil", "mm", "inch"}
COPPER_LAYER_TYPES = {"TOP", "BOTTOM", "SIGNAL", "PLANE", "INNER"}
LAYER_PHYS_UNIT_TO_MM = {"mm": 1.0, "mil": MIL_TO_MM, "0.1mm": 0.1, "inch": 25.4}
THROUGH_VIA_TYPES = {"", "NORMAL", "THROUGH", "SUTURE"}
POUR_ARC_MAX_SAG_MM = 0.005
POUR_ARC_MAX_SEGMENTS = 128
OUTLINE_ARC_MAX_SAG_MM = 0.002
OUTLINE_ARC_MAX_SEGMENTS = 128
TRACK_ARC_MAX_SEGMENTS = 256
POUR_CLOSURE_TOL_MIL = 1e-3
NON_BOM_KEYWORDS = ("QRCODE", "QR_CODE", "二维码", "LOGO", "FIDUCIAL", "MARK", "FRAME", "TITLEBLOCK", "图框")
THT_PACKAGE_HINTS = ("插件", "直插", "HDR", "PZ2.54", "PH2.0", "XH2.54", "DIP", "THT", "THROUGH", "AXIAL", "RADIAL", "TO-220", "TO-92")
BGA_HINTS = ("BGA", "WLCSP", "FBGA", "LFBGA", "TFBGA", "VFBGA", "UFBGA", "CSP")
TINY_PACKAGE_RE = re.compile(r"(?:^|[^0-9A-Z])(0201|01005)(?:[^0-9A-Z]|$)", re.IGNORECASE)


_STRICT_FINITE_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _is_finite_num(val: Any) -> bool:
    """Return True for finite int/float numbers while excluding booleans."""
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _parse_strict_finite_num(val: Any) -> float | None:
    """Parse strictly finite numeric values (int/float/decimal string); reject bool/NaN/Inf/junk."""
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            fval = float(val)
        except OverflowError:
            return None
        return fval if math.isfinite(fval) else None
    if isinstance(val, str):
        s = val.strip()
        if not s or not _STRICT_FINITE_NUM_RE.match(s):
            return None
        try:
            fval = float(s)
        except (ValueError, OverflowError):
            return None
        return fval if math.isfinite(fval) else None
    return None


def _parse_ticket_exact(raw_ticket: Any) -> tuple[int | Fraction, str | None]:
    """Parse V4 `ticket` without float precision loss (preserves arbitrary-precision integers)."""
    if raw_ticket is None:
        return 0, None
    if isinstance(raw_ticket, bool):
        return 0, "ticket 为布尔值，非合法数值"
    if isinstance(raw_ticket, int):
        return raw_ticket, None
    if isinstance(raw_ticket, float):
        if not math.isfinite(raw_ticket):
            return 0, f"ticket 不是有限数值：{raw_ticket}"
        if raw_ticket.is_integer():
            return int(raw_ticket), None
        return Fraction(raw_ticket), None
    if isinstance(raw_ticket, str):
        s = raw_ticket.strip()
        if not s:
            return 0, "ticket 为空字符串"
        try:
            return int(s), None
        except ValueError:
            pass
        try:
            d = Decimal(s)
        except InvalidOperation:
            return 0, f"ticket 无法解析为数值：{raw_ticket!r}"
        if not d.is_finite():
            return 0, f"ticket 不是有限数值：{raw_ticket!r}"
        if d == d.to_integral_value():
            return int(d), None
        return Fraction(d), None
    return 0, f"ticket 类型非法：{type(raw_ticket).__name__}"


def _ticket_rank(ticket: Any) -> int | Fraction:
    """Normalize a ticket value for exact comparison in `resolve_v4_records`."""
    if isinstance(ticket, (int, Fraction)) and not isinstance(ticket, bool):
        return ticket
    val, err = _parse_ticket_exact(ticket)
    return 0 if err else val


def _orient_2d(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_segment_2d(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> bool:
    return (
        min(ax, bx) - 1e-9 <= px <= max(ax, bx) + 1e-9
        and min(ay, by) - 1e-9 <= py <= max(ay, by) + 1e-9
    )


def _segments_intersect_2d(
    ax1: float, ay1: float, ax2: float, ay2: float, bx1: float, by1: float, bx2: float, by2: float
) -> bool:
    o1 = _orient_2d(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient_2d(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient_2d(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient_2d(bx1, by1, bx2, by2, ax2, ay2)

    if ((o1 > 1e-12 and o2 < -1e-12) or (o1 < -1e-12 and o2 > 1e-12)) and (
        (o3 > 1e-12 and o4 < -1e-12) or (o3 < -1e-12 and o4 > 1e-12)
    ):
        return True
    if abs(o1) <= 1e-12 and _on_segment_2d(ax1, ay1, ax2, ay2, bx1, by1):
        return True
    if abs(o2) <= 1e-12 and _on_segment_2d(ax1, ay1, ax2, ay2, bx2, by2):
        return True
    if abs(o3) <= 1e-12 and _on_segment_2d(bx1, by1, bx2, by2, ax1, ay1):
        return True
    if abs(o4) <= 1e-12 and _on_segment_2d(bx1, by1, bx2, by2, ax2, ay2):
        return True
    return False


def _is_simple_closed_polygon(pts: list[tuple[float, float]]) -> bool:
    """Return True iff `pts` defines a non-degenerate, non-self-intersecting closed polygon."""
    n = len(pts)
    if n < 3:
        return False
    area2 = sum(pts[k][0] * pts[(k + 1) % n][1] - pts[(k + 1) % n][0] * pts[k][1] for k in range(n))
    if abs(area2) <= 1e-6:
        return False
    segs: list[tuple[float, float, float, float, float, float, float, float, int]] = []
    for i in range(n):
        p1, p2 = pts[i], pts[(i + 1) % n]
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) <= 1e-9:
            return False
        # Adjacent edge backtrack check (prev -> p1 -> p2).
        prev = pts[(i - 1) % n]
        v1x, v1y = prev[0] - p1[0], prev[1] - p1[1]
        v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
        len1, len2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if len1 > 1e-9 and len2 > 1e-9:
            cross = v1x * v2y - v1y * v2x
            dot = v1x * v2x + v1y * v2y
            if abs(cross) <= 1e-9 * len1 * len2 and dot > 0.0:
                return False
        segs.append(
            (
                min(p1[0], p2[0]),
                min(p1[1], p2[1]),
                max(p1[0], p2[0]),
                max(p1[1], p2[1]),
                p1[0],
                p1[1],
                p2[0],
                p2[1],
                i,
            )
        )
    # X-sorted sweep-line keeps self-intersection checking near O(N log N) on large curved pours.
    segs.sort(key=lambda s: s[0])
    for a_pos in range(n):
        ax0, ay0, ax1, ay1, x1, y1, x2, y2, i = segs[a_pos]
        for b_pos in range(a_pos + 1, n):
            bx0, by0, bx1, by1, qx1, qy1, qx2, qy2, j = segs[b_pos]
            if bx0 > ax1 + 1e-9:
                break
            if by1 + 1e-9 < ay0 or ay1 + 1e-9 < by0:
                continue
            if abs(i - j) <= 1 or (i == 0 and j == n - 1) or (j == 0 and i == n - 1):
                continue
            if _segments_intersect_2d(x1, y1, x2, y2, qx1, qy1, qx2, qy2):
                return False
    return True


def decode_text_safe(raw: bytes) -> str:
    """Decode UTF-8-SIG / UTF-8 / GBK safely."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("gbk")
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace")


def compute_dir_sha256(project_path: Path) -> str:
    """Compute a deterministic SHA-256 fingerprint of all files in a project folder (read-only)."""
    root = project_path.parent if project_path.is_file() else project_path
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        h.update(rel)
        h.update(b"\x00")
        h.update(path.read_bytes())
        h.update(b"\x00")
    return h.hexdigest()


def _normalize_id(raw_id: Any) -> tuple[str, Any]:
    """Normalize record ID (which may be a stringified JSON array like '[\"LAYER\",1]')."""
    val = raw_id
    if isinstance(raw_id, str):
        t = raw_id.strip()
        if t.startswith("[") and t.endswith("]"):
            try:
                parsed = json.loads(t)
                if isinstance(parsed, list):
                    val = parsed
            except json.JSONDecodeError:
                pass
    if isinstance(val, list):
        return ",".join(str(x) for x in val), val
    return str(val if val is not None else ""), val


def _extract_layer_id(outer_id_val: Any, inner: dict[str, Any]) -> int | None:
    """Extract numeric layerId from either inner['layerId'] or outer id ['LAYER', N]."""
    raw = inner.get("layerId")
    if raw is None:
        raw = inner.get("layer")
    if isinstance(raw, list) and len(raw) >= 2:
        raw = raw[1]
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    if isinstance(outer_id_val, list) and len(outer_id_val) >= 2:
        try:
            return int(outer_id_val[1])
        except (TypeError, ValueError):
            pass
    return None


def parse_document_file(file_path: Path, rel_label: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse an .epcb2/.esch2/.epan2 file into DOCHEAD segments with exact line error reporting.

    Returns (segments, parse_errors).
    """
    text = decode_text_safe(file_path.read_bytes())
    segments: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        sep = line.find("||")
        if sep < 0:
            parse_errors.append(
                {
                    "file": rel_label,
                    "line_no": line_no,
                    "reason": "缺少记录分隔符 '||'",
                    "snippet": line[:120],
                }
            )
            continue
        outer_str = line[:sep]
        inner_str = line[sep + 2 :]
        if inner_str.endswith("|"):
            inner_str = inner_str[:-1]
        try:
            outer = json.loads(outer_str)
        except json.JSONDecodeError as exc:
            parse_errors.append(
                {
                    "file": rel_label,
                    "line_no": line_no,
                    "reason": f"外层 JSON 语法损坏：{exc.msg} (列 {exc.colno})",
                    "snippet": line[:120],
                }
            )
            continue
        if not isinstance(outer, dict):
            parse_errors.append(
                {
                    "file": rel_label,
                    "line_no": line_no,
                    "reason": "外层记录不是 JSON 对象",
                    "snippet": line[:120],
                }
            )
            continue
        try:
            inner = json.loads(inner_str) if inner_str else ""
        except json.JSONDecodeError as exc:
            parse_errors.append(
                {
                    "file": rel_label,
                    "line_no": line_no,
                    "reason": f"内层 JSON 语法损坏：{exc.msg} (列 {exc.colno})",
                    "snippet": line[:120],
                }
            )
            continue

        rec_type = str(outer.get("type") or "")
        id_str, id_val = _normalize_id(outer.get("id"))
        ticket, ticket_err = _parse_ticket_exact(outer.get("ticket"))
        if ticket_err:
            parse_errors.append(
                {
                    "file": rel_label,
                    "line_no": line_no,
                    "reason": f"非法 ticket 字段：{ticket_err}",
                    "snippet": line[:120],
                }
            )

        if rec_type == "DOCHEAD":
            if not isinstance(inner, dict):
                parse_errors.append(
                    {
                        "file": rel_label,
                        "line_no": line_no,
                        "reason": "DOCHEAD 内层数据不是 JSON 对象",
                        "snippet": line[:120],
                    }
                )
                continue
            uuid = str(inner.get("uuid") or f"doc{len(segments)}")
            doc_type = str(inner.get("docType") or "")
            client = str(inner.get("client") or outer.get("client") or "")
            # Merge repeated DOCHEAD prefix when current segment only holds META records.
            if cur is not None and cur["uuid"] == uuid and all(r["type"] == "META" for r in cur["records"]):
                if doc_type:
                    cur["docType"] = doc_type
                if client:
                    cur["client"] = client
                continue
            cur = {
                "uuid": uuid,
                "docType": doc_type,
                "client": client,
                "head": inner,
                "file": rel_label,
                "records": [],
            }
            segments.append(cur)
            continue

        if cur is None:
            cur = {
                "uuid": "implicit-doc0",
                "docType": "",
                "client": "",
                "head": {},
                "file": rel_label,
                "records": [],
            }
            segments.append(cur)

        rec_client = str(outer.get("client") or cur.get("client") or "")
        cur["records"].append(
            {
                "type": rec_type,
                "id": id_str,
                "id_val": id_val,
                "ticket": ticket,
                "client": rec_client,
                "data": inner,
                "line_no": line_no,
            }
        )

    return segments, parse_errors


def resolve_v4_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply V4 conflict resolution: higher ticket wins; on tie, larger client wins.

    Empty string `""` or empty dict `{}` acts as a deletion tombstone.
    """
    winners: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in records:
        key = (rec["type"], rec["id"])
        prev = winners.get(key)
        if prev is None:
            winners[key] = rec
            continue
        cur_rank = (_ticket_rank(rec.get("ticket")), str(rec.get("client") or ""))
        prev_rank = (_ticket_rank(prev.get("ticket")), str(prev.get("client") or ""))
        if cur_rank >= prev_rank:
            winners[key] = rec

    active: list[dict[str, Any]] = []
    for rec in winners.values():
        data = rec["data"]
        if data == "" or data is None:
            continue
        if isinstance(data, dict) and len(data) == 0:
            continue
        active.append(rec)
    return active


def _points_from_single_path(path: list[Any]) -> list[tuple[float, float]]:
    """Extract bounding points from an EasyEDA single polygon path array."""
    pts: list[tuple[float, float]] = []
    if not path or not isinstance(path, list):
        return pts
    head = path[0]
    if head == "R" and len(path) >= 5 and all(_is_finite_num(path[k]) for k in range(1, 5)):
        x, y, w, h = float(path[1]), float(path[2]), float(path[3]), float(path[4])
        rot = float(path[5]) if len(path) >= 6 and _is_finite_num(path[5]) else 0.0
        # EasyEDA R: x, y is top-left (in Y-up or Y-down, width along +x, height along -y/+y).
        # Compute 4 corners relative to (x, y) and rotate by rot degrees.
        rad = math.radians(rot)
        ca, sa = math.cos(rad), math.sin(rad)
        for dx, dy in ((0.0, 0.0), (w, 0.0), (w, -h), (0.0, -h)):
            rx = x + dx * ca - dy * sa
            ry = y + dx * sa + dy * ca
            pts.append((rx, ry))
        return pts
    if head == "CIRCLE" and len(path) >= 4 and all(_is_finite_num(path[k]) for k in range(1, 4)):
        cx, cy, r = float(path[1]), float(path[2]), abs(float(path[3]))
        pts.extend([(cx - r, cy), (cx + r, cy), (cx, cy - r), (cx, cy + r)])
        return pts

    # Generic vertex stream: X Y ("L"|"ARC"|"CARC"|"C"|"Q"|"Z") ...
    # Per easyeda-viewer (`geom.ts`): ARC/CARC takes `angleDeg, endX, endY`.
    i = 0
    n = len(path)
    mode = "L"
    while i < n:
        tok = path[i]
        if isinstance(tok, str):
            mode = tok.upper()
            i += 1
            continue
        if mode in ("ARC", "CARC"):
            if i + 2 < n and all(_is_finite_num(path[j]) for j in (i, i + 1, i + 2)):
                angle_deg, ex, ey = float(path[i]), float(path[i + 1]), float(path[i + 2])
                if pts and abs(angle_deg) > 1e-3:
                    sx, sy = pts[-1]
                    pts.extend(_sample_arc_points(sx, sy, ex, ey, angle_deg))
                pts.append((ex, ey))
                i += 3
                mode = "L"
                continue
        if mode == "C" and i + 5 < n and all(_is_finite_num(path[j]) for j in range(i, i + 6)):
            pts.extend([(float(path[i]), float(path[i + 1])), (float(path[i + 2]), float(path[i + 3])), (float(path[i + 4]), float(path[i + 5]))])
            i += 6
            mode = "L"
            continue
        if mode == "Q" and i + 3 < n and all(_is_finite_num(path[j]) for j in range(i, i + 4)):
            pts.extend([(float(path[i]), float(path[i + 1])), (float(path[i + 2]), float(path[i + 3]))])
            i += 4
            mode = "L"
            continue
        if i + 1 < n and _is_finite_num(path[i]) and _is_finite_num(path[i + 1]):
            pts.append((float(path[i]), float(path[i + 1])))
            i += 2
        else:
            i += 1
    return pts


def _scale_path_item(item: list[Any], scale: float) -> list[Any] | None:
    """Scale coordinate values of a flat EasyEDA path item by `scale` (preserving tokens & angles).

    Matches `easyeda-viewer/src/core/render/geom.ts` `scalePathItem` (POURED.pourFill uses 0.1x doc units).
    """
    if not isinstance(item, list) or not item:
        return None
    head = item[0]
    if head == "CIRCLE":
        if len(item) != 4 or not all(_is_finite_num(v) for v in item[1:4]):
            return None
        return ["CIRCLE", float(item[1]) * scale, float(item[2]) * scale, float(item[3]) * scale]
    if head == "R":
        if len(item) not in (5, 6, 7) or not all(_is_finite_num(v) for v in item[1:]):
            return None
        out_r: list[Any] = [
            "R",
            float(item[1]) * scale,
            float(item[2]) * scale,
            float(item[3]) * scale,
            float(item[4]) * scale,
        ]
        if len(item) >= 6:
            out_r.append(float(item[5]))  # rotation degrees
        if len(item) >= 7:
            out_r.append(float(item[6]) * scale)  # corner radius in length units
        return out_r

    out: list[Any] = []
    i = 0
    n = len(item)
    while i < n:
        v = item[i]
        if isinstance(v, str):
            up = v.upper()
            out.append(v)
            i += 1
            if up in ("ARC", "CARC"):
                if i + 2 >= n or not all(_is_finite_num(item[j]) for j in (i, i + 1, i + 2)):
                    return None
                out.extend([float(item[i]), float(item[i + 1]) * scale, float(item[i + 2]) * scale])
                i += 3
            elif up == "C":
                if i + 5 >= n or not all(_is_finite_num(item[j]) for j in range(i, i + 6)):
                    return None
                out.extend([float(item[j]) * scale for j in range(i, i + 6)])
                i += 6
            elif up == "Q":
                if i + 3 >= n or not all(_is_finite_num(item[j]) for j in range(i, i + 4)):
                    return None
                out.extend([float(item[j]) * scale for j in range(i, i + 4)])
                i += 4
            continue
        if not _is_finite_num(v):
            return None
        out.append(float(v) * scale)
        i += 1
    return out


def _sample_arc_points(
    sx: float, sy: float, ex: float, ey: float, angle_deg: float, steps: int | None = None
) -> list[tuple[float, float]]:
    """Sample points along a circular arc defined by start, end, and sweep angle (degrees)."""
    dx, dy = ex - sx, ey - sy
    chord = math.hypot(dx, dy)
    if chord < 1e-9 or abs(angle_deg) < 1e-6 or abs(angle_deg) >= 359.999:
        return [(sx, sy), (ex, ey)]
    rad = math.radians(angle_deg)
    half = rad / 2.0
    sin_half = math.sin(half)
    if abs(sin_half) < 1e-9:
        return [(sx, sy), (ex, ey)]
    radius = abs(chord / (2.0 * sin_half))
    if steps is None:
        steps, _, _ = _compute_arc_segs_and_sag_mm(radius, rad, max_segs=TRACK_ARC_MAX_SEGMENTS)
    steps = max(1, int(steps))
    midx, midy = (sx + ex) / 2.0, (sy + ey) / 2.0
    d_center = chord / (2.0 * math.tan(half))
    # Perpendicular to chord
    nx, ny = -dy / chord, dx / chord
    cx = midx + nx * d_center
    cy = midy + ny * d_center
    start_ang = math.atan2(sy - cy, sx - cx)
    out: list[tuple[float, float]] = []
    for k in range(steps + 1):
        a = start_ang + rad * (k / steps)
        out.append((cx + radius * math.cos(a), cy + radius * math.sin(a)))
    return out


def _sample_rounded_rect_points(
    x: float, y: float, w: float, h: float, rot_deg: float = 0.0, radius: float = 0.0, corner_steps: int = 8
) -> list[tuple[float, float]]:
    """Sample closed boundary vertices of an EasyEDA rectangle `['R', x, y, w, h, rot, radius]`."""
    r = max(0.0, min(abs(radius), abs(w) / 2.0, abs(h) / 2.0))
    # EasyEDA R: (x, y) is top-left in Y-up coords, width along +x, height along -y.
    sx = 1.0 if w >= 0 else -1.0
    sy = 1.0 if h >= 0 else -1.0
    aw, ah = abs(w), abs(h)

    if r < 1e-6:
        local = [(0.0, 0.0), (w, 0.0), (w, -h), (0.0, -h)]
    else:
        local = []
        # Corners in clockwise order starting at top-left arc -> top-right -> bottom-right -> bottom-left.
        corners = [
            (r, -r, math.pi, math.pi / 2.0),          # top-left
            (aw - r, -r, math.pi / 2.0, 0.0),         # top-right
            (aw - r, -(ah - r), 0.0, -math.pi / 2.0), # bottom-right
            (r, -(ah - r), -math.pi / 2.0, -math.pi), # bottom-left
        ]
        for cx, cy, a0, a1 in corners:
            for k in range(corner_steps + 1):
                a = a0 + (a1 - a0) * (k / corner_steps)
                local.append((sx * (cx + r * math.cos(a)), sy * (cy + r * math.sin(a))))

    rad = math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return [(x + dx * ca - dy * sa, y + dx * sa + dy * ca) for dx, dy in local]


def _angle_in_arc(theta: float, a0: float, sweep: float, tol: float = 1e-11) -> bool:
    """Return True iff angle `theta` (radians) lies within directed arc `[a0, a0 + sweep]`."""
    two_pi = 2.0 * math.pi
    if sweep >= 0.0:
        delta = (theta - a0) % two_pi
        return delta <= sweep + tol or (two_pi - delta) <= tol
    delta = (a0 - theta) % two_pi
    return delta <= (-sweep) + tol or (two_pi - delta) <= tol


def _arc_exact_bbox_mm(
    cx: float,
    cy: float,
    r: float,
    a0: float,
    sweep: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> tuple[float, float, float, float]:
    """Return exact analytic axis-aligned bounding box of a circular arc."""
    min_x = x1 if x1 <= x2 else x2
    max_x = x2 if x1 <= x2 else x1
    min_y = y1 if y1 <= y2 else y2
    max_y = y2 if y1 <= y2 else y1
    for crit, px, py in (
        (0.0, cx + r, cy),
        (math.pi * 0.5, cx, cy + r),
        (math.pi, cx - r, cy),
        (-math.pi * 0.5, cx, cy - r),
    ):
        if _angle_in_arc(crit, a0, sweep):
            if px < min_x:
                min_x = px
            if px > max_x:
                max_x = px
            if py < min_y:
                min_y = py
            if py > max_y:
                max_y = py
    return (min_x, min_y, max_x, max_y)


def _outline_prim_bbox_mm(prim: dict[str, Any]) -> tuple[float, float, float, float]:
    """Return exact analytic bounding box of an outline primitive dict in mm."""
    x1 = float(prim["x1_mm"])
    y1 = float(prim["y1_mm"])
    x2 = float(prim["x2_mm"])
    y2 = float(prim["y2_mm"])
    if prim.get("kind") == "arc":
        return _arc_exact_bbox_mm(
            float(prim["cx_mm"]),
            float(prim["cy_mm"]),
            float(prim["radius_mm"]),
            float(prim["start_ang_rad"]),
            float(prim["sweep_rad"]),
            x1,
            y1,
            x2,
            y2,
        )
    return (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))


def _line_prim_mm(x1_mil: float, y1_mil: float, x2_mil: float, y2_mil: float) -> dict[str, Any]:
    return {
        "kind": "line",
        "x1_mm": x1_mil * MIL_TO_MM,
        "y1_mm": y1_mil * MIL_TO_MM,
        "x2_mm": x2_mil * MIL_TO_MM,
        "y2_mm": y2_mil * MIL_TO_MM,
    }


def _arc_prim_from_endpoints_mil(
    sx: float, sy: float, ex: float, ey: float, ang_deg: float
) -> tuple[dict[str, Any] | None, str | None]:
    """Build exact analytic arc primitive (mm) from EasyEDA `(sx, sy, ex, ey, angle_deg)`."""
    if not all(math.isfinite(v) for v in (sx, sy, ex, ey, ang_deg)):
        return None, "invalid_outline_arc_params"
    if abs(ang_deg) < 1e-6 or abs(ang_deg) >= 359.999:
        return None, "invalid_outline_arc_angle"
    dx, dy = ex - sx, ey - sy
    chord = math.hypot(dx, dy)
    if chord < 1e-9:
        return None, "degenerate_outline_arc_chord"
    rad = math.radians(ang_deg)
    half = rad / 2.0
    sin_half = math.sin(half)
    if abs(sin_half) < 1e-9:
        return None, "degenerate_outline_arc_angle"
    radius = abs(chord / (2.0 * sin_half))
    midx, midy = (sx + ex) / 2.0, (sy + ey) / 2.0
    d_center = chord / (2.0 * math.tan(half))
    nx, ny = -dy / chord, dx / chord
    cx = midx + nx * d_center
    cy = midy + ny * d_center
    start_ang = math.atan2(sy - cy, sx - cx)
    if not all(math.isfinite(v) for v in (cx, cy, radius, start_ang, rad)) or radius <= 0.0:
        return None, "invalid_outline_arc_geometry"
    return (
        {
            "kind": "arc",
            "x1_mm": sx * MIL_TO_MM,
            "y1_mm": sy * MIL_TO_MM,
            "x2_mm": ex * MIL_TO_MM,
            "y2_mm": ey * MIL_TO_MM,
            "cx_mm": cx * MIL_TO_MM,
            "cy_mm": cy * MIL_TO_MM,
            "radius_mm": radius * MIL_TO_MM,
            "start_ang_rad": start_ang,
            "sweep_rad": rad,
        },
        None,
    )


def _rounded_rect_prims_mm(
    x: float, y: float, w: float, h: float, rot_deg: float = 0.0, radius: float = 0.0
) -> list[dict[str, Any]]:
    """Build exact line/arc primitives (mm) for an EasyEDA rect `['R', x, y, w, h, rot, radius]`."""
    sx = 1.0 if w >= 0.0 else -1.0
    sy = 1.0 if h >= 0.0 else -1.0
    aw, ah = abs(w), abs(h)
    r = max(0.0, min(abs(radius), aw / 2.0, ah / 2.0))
    rad = math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)

    def _tf(lx: float, ly: float) -> tuple[float, float]:
        dx, dy = sx * lx, sy * ly
        return (x + dx * ca - dy * sa, y + dx * sa + dy * ca)

    if r < 1e-6:
        pts = [_tf(0.0, 0.0), _tf(aw, 0.0), _tf(aw, -ah), _tf(0.0, -ah)]
        prims: list[dict[str, Any]] = []
        for i in range(4):
            p1, p2 = pts[i], pts[(i + 1) % 4]
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-6:
                prims.append(_line_prim_mm(p1[0], p1[1], p2[0], p2[1]))
        return prims

    corners = (
        (r, -r, math.pi, math.pi / 2.0),           # top-left
        (aw - r, -r, math.pi / 2.0, 0.0),          # top-right
        (aw - r, -(ah - r), 0.0, -math.pi / 2.0),  # bottom-right
        (r, -(ah - r), -math.pi / 2.0, -math.pi),  # bottom-left
    )
    sweep_rad = (-math.pi / 2.0) * (sx * sy)
    corner_arcs: list[dict[str, Any]] = []
    corner_starts: list[tuple[float, float]] = []
    corner_ends: list[tuple[float, float]] = []
    for cx_l, cy_l, a0_l, a1_l in corners:
        wcx, wcy = _tf(cx_l, cy_l)
        wsx, wsy = _tf(cx_l + r * math.cos(a0_l), cy_l + r * math.sin(a0_l))
        wex, wey = _tf(cx_l + r * math.cos(a1_l), cy_l + r * math.sin(a1_l))
        ux, uy = sx * math.cos(a0_l), sy * math.sin(a0_l)
        wux, wuy = ux * ca - uy * sa, ux * sa + uy * ca
        start_ang = math.atan2(wuy, wux)
        corner_starts.append((wsx, wsy))
        corner_ends.append((wex, wey))
        corner_arcs.append(
            {
                "kind": "arc",
                "x1_mm": wsx * MIL_TO_MM,
                "y1_mm": wsy * MIL_TO_MM,
                "x2_mm": wex * MIL_TO_MM,
                "y2_mm": wey * MIL_TO_MM,
                "cx_mm": wcx * MIL_TO_MM,
                "cy_mm": wcy * MIL_TO_MM,
                "radius_mm": r * MIL_TO_MM,
                "start_ang_rad": start_ang,
                "sweep_rad": sweep_rad,
            }
        )

    prims = []
    for i in range(4):
        prims.append(corner_arcs[i])
        p_end = corner_ends[i]
        p_nxt = corner_starts[(i + 1) % 4]
        if math.hypot(p_nxt[0] - p_end[0], p_nxt[1] - p_end[1]) > 1e-6:
            prims.append(_line_prim_mm(p_end[0], p_end[1], p_nxt[0], p_nxt[1]))
    return prims


def _circle_prims_mm(cx: float, cy: float, r: float) -> list[dict[str, Any]]:
    """Split a circle into two exact 180-degree semicircle arc primitives (mm)."""
    cx_mm, cy_mm, r_mm = cx * MIL_TO_MM, cy * MIL_TO_MM, r * MIL_TO_MM
    return [
        {
            "kind": "arc",
            "x1_mm": (cx + r) * MIL_TO_MM,
            "y1_mm": cy_mm,
            "x2_mm": (cx - r) * MIL_TO_MM,
            "y2_mm": cy_mm,
            "cx_mm": cx_mm,
            "cy_mm": cy_mm,
            "radius_mm": r_mm,
            "start_ang_rad": 0.0,
            "sweep_rad": math.pi,
        },
        {
            "kind": "arc",
            "x1_mm": (cx - r) * MIL_TO_MM,
            "y1_mm": cy_mm,
            "x2_mm": (cx + r) * MIL_TO_MM,
            "y2_mm": cy_mm,
            "cx_mm": cx_mm,
            "cy_mm": cy_mm,
            "radius_mm": r_mm,
            "start_ang_rad": math.pi,
            "sweep_rad": math.pi,
        },
    ]


def _outline_prims_from_single_path_mil(
    path: list[Any], *, force_close_poly: bool = False
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Strictly parse one Layer 11 POLY subpath into exact line/arc primitives (mm)."""
    if not isinstance(path, list) or not path:
        return None, "malformed_outline_poly_path"
    head = path[0]
    if head == "R":
        if len(path) not in (5, 6, 7):
            return None, "invalid_outline_rect_arity"
        nums = [_parse_strict_finite_num(v) for v in path[1:]]
        if any(v is None for v in nums):
            return None, "invalid_outline_rect_params"
        x, y, w, h = nums[0], nums[1], nums[2], nums[3]  # type: ignore[assignment]
        assert x is not None and y is not None and w is not None and h is not None
        rot = nums[4] if len(nums) >= 5 else 0.0
        radius = nums[5] if len(nums) >= 6 else 0.0
        assert rot is not None and radius is not None
        if w == 0.0 or h == 0.0 or radius < 0.0:
            return None, "invalid_outline_rect_dimensions"
        return _rounded_rect_prims_mm(x, y, w, h, rot, radius), None
    if head == "CIRCLE":
        if len(path) != 4:
            return None, "invalid_outline_circle_arity"
        nums = [_parse_strict_finite_num(v) for v in path[1:4]]
        if any(v is None for v in nums):
            return None, "invalid_outline_circle_params"
        cx, cy, r = nums[0], nums[1], nums[2]
        assert cx is not None and cy is not None and r is not None
        if r <= 0.0:
            return None, "invalid_outline_circle_radius"
        return _circle_prims_mm(cx, cy, r), None

    prims: list[dict[str, Any]] = []
    i = 0
    n = len(path)
    mode = "L"
    cur_pt: tuple[float, float] | None = None
    first_pt: tuple[float, float] | None = None
    explicit_close = force_close_poly
    saw_close = False
    expect_coord = False
    while i < n:
        tok = path[i]
        if isinstance(tok, str):
            up = tok.upper()
            if up == "M":
                if expect_coord:
                    return None, "truncated_outline_poly_opcode"
                if cur_pt is not None and not saw_close:
                    if explicit_close and first_pt is not None and math.hypot(first_pt[0] - cur_pt[0], first_pt[1] - cur_pt[1]) > 1e-6:
                        prims.append(_line_prim_mm(cur_pt[0], cur_pt[1], first_pt[0], first_pt[1]))
                    else:
                        return None, "unsupported_outline_opcode"
                cur_pt = None
                first_pt = None
                saw_close = False
                explicit_close = force_close_poly
                mode = "M"
                expect_coord = True
                i += 1
                continue
            if up == "L":
                if saw_close or cur_pt is None or expect_coord:
                    return None, "invalid_outline_poly_opcode_order"
                mode = "L"
                expect_coord = True
                i += 1
                continue
            if up in ("ARC", "CARC"):
                if saw_close or cur_pt is None or expect_coord:
                    return None, "invalid_outline_arc_opcode_order"
                mode = up
                expect_coord = True
                i += 1
                continue
            if up in ("Z", "CLOSE"):
                if saw_close or first_pt is None or cur_pt is None or expect_coord:
                    return None, "invalid_outline_poly_close"
                if math.hypot(first_pt[0] - cur_pt[0], first_pt[1] - cur_pt[1]) > 1e-6:
                    prims.append(_line_prim_mm(cur_pt[0], cur_pt[1], first_pt[0], first_pt[1]))
                cur_pt = first_pt
                saw_close = True
                explicit_close = False
                expect_coord = False
                i += 1
                continue
            return None, "unsupported_outline_opcode"
        if saw_close:
            return None, "trailing_tokens_after_outline_close"
        if mode in ("ARC", "CARC"):
            if i + 2 >= n or cur_pt is None:
                return None, "truncated_outline_arc"
            a_vals = [_parse_strict_finite_num(path[j]) for j in (i, i + 1, i + 2)]
            if any(v is None for v in a_vals):
                return None, "invalid_outline_arc_params"
            ang_deg, ex, ey = a_vals[0], a_vals[1], a_vals[2]
            assert ang_deg is not None and ex is not None and ey is not None
            arc_prim, arc_err = _arc_prim_from_endpoints_mil(cur_pt[0], cur_pt[1], ex, ey, ang_deg)
            if arc_prim is None:
                return None, arc_err or "invalid_outline_arc"
            prims.append(arc_prim)
            cur_pt = (ex, ey)
            mode = "L"
            expect_coord = False
            i += 3
            continue
        if i + 1 >= n:
            return None, "odd_outline_poly_coordinate"
        px = _parse_strict_finite_num(path[i])
        py = _parse_strict_finite_num(path[i + 1])
        if px is None or py is None:
            return None, "invalid_outline_poly_coordinate"
        nxt = (px, py)
        if cur_pt is None:
            cur_pt = nxt
            first_pt = nxt
        else:
            if math.hypot(nxt[0] - cur_pt[0], nxt[1] - cur_pt[1]) > 1e-6:
                prims.append(_line_prim_mm(cur_pt[0], cur_pt[1], nxt[0], nxt[1]))
            cur_pt = nxt
        mode = "L"
        expect_coord = False
        i += 2

    if expect_coord or first_pt is None or cur_pt is None:
        return None, "incomplete_outline_poly_path"
    if explicit_close and math.hypot(first_pt[0] - cur_pt[0], first_pt[1] - cur_pt[1]) > 1e-6:
        prims.append(_line_prim_mm(cur_pt[0], cur_pt[1], first_pt[0], first_pt[1]))
    if not prims:
        return None, "empty_or_degenerate_outline_poly"
    return prims, None


def _sample_exact_arc_prim_segments_mm(
    prim: dict[str, Any],
    prim_index: int,
    *,
    max_sag_mm: float = OUTLINE_ARC_MAX_SAG_MM,
    max_segs: int = OUTLINE_ARC_MAX_SEGMENTS,
) -> list[dict[str, Any]]:
    """Sample an exact outline arc primitive into adaptive-sagitta chords tagged with `prim_index`."""
    cx = float(prim["cx_mm"])
    cy = float(prim["cy_mm"])
    r = float(prim["radius_mm"])
    a0 = float(prim["start_ang_rad"])
    sw = float(prim["sweep_rad"])
    steps, _, _ = _compute_arc_segs_and_sag_mm(r / MIL_TO_MM, sw, max_sag_mm=max_sag_mm, max_segs=max_segs)
    if abs(sw) >= math.pi - 1e-6:
        steps = max(4, steps)
    elif abs(sw) >= math.pi * 0.5 - 1e-6:
        steps = max(2, steps)
    pts: list[tuple[float, float]] = [(float(prim["x1_mm"]), float(prim["y1_mm"]))]
    for k in range(1, steps):
        a = a0 + sw * (k / steps)
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    pts.append((float(prim["x2_mm"]), float(prim["y2_mm"])))
    out: list[dict[str, Any]] = []
    for k in range(len(pts) - 1):
        p1, p2 = pts[k], pts[k + 1]
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-9:
            out.append(
                {
                    "x1_mm": p1[0],
                    "y1_mm": p1[1],
                    "x2_mm": p2[0],
                    "y2_mm": p2[1],
                    "kind": "arc",
                    "prim_index": prim_index,
                }
            )
    return out


def _extract_layer11_outline(
    active_recs: list[dict[str, Any]],
    *,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Unified strictly validated Layer 11 Board Outline extractor.

    Single source of truth for exact analytic bbox (`raw_width_mm`, `raw_height_mm`),
    exact analytic primitives (`outline_primitives`), adaptive-sagitta closure/clip segments
    (`outline_segments` carrying `prim_index`), and `unverified_outline_primitives`.
    """
    outline_primitives: list[dict[str, Any]] = []
    outline_segments: list[dict[str, Any]] = []
    unverified_outline_primitives: list[dict[str, Any]] = []
    outline_sources = 0

    def _record_unverified(rec: dict[str, Any], tp: str, reason: str, msg: str) -> None:
        unverified_outline_primitives.append(
            {
                "id": str(rec["id"]),
                "type": tp,
                "layer_id": 11,
                "reason": reason,
            }
        )
        if warnings is not None:
            warnings.append(msg)

    for rec in active_recs:
        tp = str(rec.get("type") or "")
        d = rec.get("data")
        if not isinstance(d, dict):
            continue
        lid = _extract_layer_id(rec["id_val"], d)
        if lid != 11:
            continue
        # Skip non-geometry metadata records (e.g., LAYER definition, text labels).
        if tp not in ("POLY", "LINE", "ARC", "CARC"):
            continue
        safe_id = sanitize_untrusted_text(str(rec["id"]), max_len=48)
        rec_prims: list[dict[str, Any]] = []

        if tp == "POLY":
            path = d.get("path")
            force_close = bool(d.get("closed"))
            if not isinstance(path, list) or not path:
                _record_unverified(
                    rec,
                    tp,
                    "malformed_outline_poly_path",
                    f"Layer 11 板框多段线 {safe_id} path 缺失或非有效数组，已计入未核验板框图元",
                )
                continue
            if isinstance(path[0], list):
                poly_err: str | None = None
                for sub in path:
                    sub_prims, sub_err = _outline_prims_from_single_path_mil(sub, force_close_poly=force_close)
                    if sub_prims is None:
                        poly_err = sub_err or "malformed_outline_poly_subpath"
                        break
                    rec_prims.extend(sub_prims)
                if poly_err is not None or not rec_prims:
                    _record_unverified(
                        rec,
                        tp,
                        poly_err or "empty_or_degenerate_outline_poly",
                        f"Layer 11 板框多段线 {safe_id} 存在非法/不支持子路径（{poly_err or 'empty'}），已计入未核验板框图元",
                    )
                    continue
            else:
                sub_prims, poly_err = _outline_prims_from_single_path_mil(path, force_close_poly=force_close)
                if sub_prims is None:
                    _record_unverified(
                        rec,
                        tp,
                        poly_err or "malformed_outline_poly_path",
                        f"Layer 11 板框多段线 {safe_id} 存在非法/不支持图元（{poly_err or 'invalid'}），已计入未核验板框图元",
                    )
                    continue
                rec_prims.extend(sub_prims)
        elif tp == "LINE":
            coords = [_parse_strict_finite_num(d.get(k)) for k in ("startX", "startY", "endX", "endY")]
            if any(v is None for v in coords):
                _record_unverified(
                    rec,
                    tp,
                    "invalid_or_missing_outline_line_endpoints",
                    f"Layer 11 板框直线 {safe_id} 端点缺失或非有限数值，已计入未核验板框图元",
                )
                continue
            sx, sy, ex, ey = coords  # type: ignore[misc]
            assert sx is not None and sy is not None and ex is not None and ey is not None
            if math.hypot(ex - sx, ey - sy) > 1e-6:
                rec_prims.append(_line_prim_mm(sx, sy, ex, ey))
        elif tp in ("ARC", "CARC"):
            coords = [_parse_strict_finite_num(d.get(k)) for k in ("startX", "startY", "endX", "endY")]
            if any(v is None for v in coords):
                _record_unverified(
                    rec,
                    tp,
                    "invalid_or_missing_outline_arc_endpoints",
                    f"Layer 11 板框圆弧 {safe_id} 端点缺失或非有限数值，已计入未核验板框图元（禁止降级为直线）",
                )
                continue
            ang = _parse_strict_finite_num(d.get("angle")) if "angle" in d else None
            if ang is None:
                _record_unverified(
                    rec,
                    tp,
                    "invalid_or_missing_outline_arc_angle",
                    f"Layer 11 板框圆弧 {safe_id} 角度缺失或非有限数值，已计入未核验板框图元（禁止降级为直线）",
                )
                continue
            sx, sy, ex, ey = coords  # type: ignore[misc]
            assert sx is not None and sy is not None and ex is not None and ey is not None
            arc_prim, arc_err = _arc_prim_from_endpoints_mil(sx, sy, ex, ey, ang)
            if arc_prim is None:
                _record_unverified(
                    rec,
                    tp,
                    arc_err or "invalid_outline_arc",
                    f"Layer 11 板框圆弧 {safe_id} 参数非法/退化（{arc_err or 'invalid'}），已计入未核验板框图元（禁止降级为直线）",
                )
                continue
            rec_prims.append(arc_prim)

        if not rec_prims:
            continue
        outline_sources += 1
        for prim in rec_prims:
            prim_index = len(outline_primitives)
            outline_primitives.append(prim)
            if prim["kind"] == "arc":
                outline_segments.extend(_sample_exact_arc_prim_segments_mm(prim, prim_index))
            else:
                if math.hypot(prim["x2_mm"] - prim["x1_mm"], prim["y2_mm"] - prim["y1_mm"]) > 1e-9:
                    outline_segments.append(
                        {
                            "x1_mm": prim["x1_mm"],
                            "y1_mm": prim["y1_mm"],
                            "x2_mm": prim["x2_mm"],
                            "y2_mm": prim["y2_mm"],
                            "kind": "line",
                            "prim_index": prim_index,
                        }
                    )

    if not outline_primitives:
        return {
            "raw_width_mm": None,
            "raw_height_mm": None,
            "outline_source": "missing_outline_layer11",
            "outline_segments": outline_segments,
            "outline_primitives": outline_primitives,
            "unverified_outline_primitives": unverified_outline_primitives,
        }

    bbs = [_outline_prim_bbox_mm(p) for p in outline_primitives]
    min_x = min(b[0] for b in bbs)
    min_y = min(b[1] for b in bbs)
    max_x = max(b[2] for b in bbs)
    max_y = max(b[3] for b in bbs)
    return {
        "raw_width_mm": max_x - min_x,
        "raw_height_mm": max_y - min_y,
        "outline_source": f"layer11_bbox ({outline_sources} primitives, mil->mm)",
        "outline_segments": outline_segments,
        "outline_primitives": outline_primitives,
        "unverified_outline_primitives": unverified_outline_primitives,
    }


def _extract_outline_segments_mm(
    active_recs: list[dict[str, Any]],
    *,
    warnings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract Board Outline Layer (Layer 11) primitives as adaptive mm segments."""
    return _extract_layer11_outline(active_recs, warnings=warnings)["outline_segments"]


def _polygon_from_single_path_mil_ex(path: list[Any]) -> tuple[list[tuple[float, float]] | None, str | None]:
    """Parse a simple solid closed boundary polygon in mil, returning `(pts, error_reason)`."""
    if not path or not isinstance(path, list):
        return None, "unsupported_pour_path"
    head = path[0]
    if head == "R":
        if len(path) not in (5, 6, 7) or not all(_is_finite_num(v) for v in path[1:]):
            return None, "unsupported_pour_path"
        x, y, w, h = float(path[1]), float(path[2]), float(path[3]), float(path[4])
        if w <= 0.0 or h <= 0.0:
            return None, "unsupported_pour_path"
        rot = float(path[5]) if len(path) >= 6 else 0.0
        radius = float(path[6]) if len(path) >= 7 else 0.0
        if radius < 0.0:
            return None, "unsupported_pour_path"
        # Reference renderer `geom.ts:81-86` ignores R rotation; fail closed on rotated POUR rects.
        if abs(rot) > 1e-6:
            return None, "ambiguous_pour_rect_rotation"
        eff_r = min(abs(radius), abs(w) / 2.0, abs(h) / 2.0)
        if eff_r > 1e-6:
            corner_steps, _, exceeds = _compute_arc_segs_and_sag_mm(eff_r, math.pi / 2.0)
            if exceeds:
                return None, "arc_chord_error_exceeds_limit"
        else:
            corner_steps = 1
        pts = _sample_rounded_rect_points(x, y, w, h, rot, radius, corner_steps=corner_steps)
        if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-6:
            pts.pop()
        return (pts, None) if _is_simple_closed_polygon(pts) else (None, "self_intersecting_or_degenerate_pour_ring")
    if head == "CIRCLE":
        if len(path) != 4 or not all(_is_finite_num(v) for v in path[1:4]):
            return None, "unsupported_pour_path"
        cx, cy, r = float(path[1]), float(path[2]), float(path[3])
        if r <= 1e-6:
            return None, "unsupported_pour_path"
        raw_steps, _, exceeds = _compute_arc_segs_and_sag_mm(r, 2.0 * math.pi, max_segs=POUR_ARC_MAX_SEGMENTS * 2)
        if exceeds:
            return None, "arc_chord_error_exceeds_limit"
        steps = max(12, raw_steps)
        pts = [
            (cx + r * math.cos(2.0 * math.pi * k / steps), cy + r * math.sin(2.0 * math.pi * k / steps))
            for k in range(steps)
        ]
        return (pts, None) if _is_simple_closed_polygon(pts) else (None, "self_intersecting_or_degenerate_pour_ring")

    # Reject vertex streams containing curves/holes/unknown opcodes, trailing garbage, unclosed
    # rings, self-intersections, or multiple flat subpaths (e.g. M...Z M...Z).
    pts: list[tuple[float, float]] = []
    first_pt: tuple[float, float] | None = None
    last_pt: tuple[float, float] | None = None
    i = 0
    n = len(path)
    saw_move = False
    saw_close = False
    expect_coord_after_op = False
    while i < n:
        tok = path[i]
        if isinstance(tok, str):
            up = tok.upper()
            if up == "M":
                if saw_move or pts or saw_close:
                    return None, "unsupported_pour_path"
                saw_move = True
                expect_coord_after_op = True
                i += 1
                continue
            if up in ("Z", "CLOSE"):
                if saw_close or not pts or expect_coord_after_op:
                    return None, "unsupported_pour_path"
                saw_close = True
                i += 1
                continue
            if up == "L":
                if saw_close or not pts or expect_coord_after_op:
                    return None, "unsupported_pour_path"
                expect_coord_after_op = True
                i += 1
                continue
            return None, "unsupported_pour_path"
        if saw_close:
            return None, "unsupported_pour_path"
        if i + 1 < n and _is_finite_num(path[i]) and _is_finite_num(path[i + 1]):
            pt = (float(path[i]), float(path[i + 1]))
            if first_pt is None:
                first_pt = pt
            last_pt = pt
            expect_coord_after_op = False
            if not pts or math.hypot(pt[0] - pts[-1][0], pt[1] - pts[-1][1]) > 1e-6:
                pts.append(pt)
            i += 2
        else:
            return None, "unsupported_pour_path"
    if expect_coord_after_op or first_pt is None or last_pt is None:
        return None, "unsupported_pour_path"
    is_closed = saw_close or (math.hypot(first_pt[0] - last_pt[0], first_pt[1] - last_pt[1]) <= 1e-6)
    if not is_closed:
        return None, "unclosed_pour_ring"
    if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-6:
        pts.pop()
    if not _is_simple_closed_polygon(pts):
        return None, "self_intersecting_or_degenerate_pour_ring"
    return pts, None


def _polygon_from_single_path_mil(path: list[Any]) -> list[tuple[float, float]] | None:
    """Parse a simple solid closed boundary polygon in mil, or return None if ambiguous/unsupported."""
    pts, _ = _polygon_from_single_path_mil_ex(path)
    return pts


def _is_non_solid_pour_type(pour_data: dict[str, Any]) -> bool:
    pt = pour_data.get("pourType")
    if isinstance(pt, str):
        val = pt.strip().upper()
        return bool(val and val != "SOLID")
    if isinstance(pt, dict):
        inner_pt = pt.get("pourType")
        if isinstance(inner_pt, str):
            val = inner_pt.strip().upper()
            return bool(val and val != "SOLID")
    return False


def _bbox_from_points_mm(pts_mil: list[tuple[float, float]]) -> dict[str, float | None]:
    if not pts_mil:
        return {"min_x_mm": None, "min_y_mm": None, "max_x_mm": None, "max_y_mm": None}
    return {
        "min_x_mm": round(min(p[0] for p in pts_mil) * MIL_TO_MM, 5),
        "min_y_mm": round(min(p[1] for p in pts_mil) * MIL_TO_MM, 5),
        "max_x_mm": round(max(p[0] for p in pts_mil) * MIL_TO_MM, 5),
        "max_y_mm": round(max(p[1] for p in pts_mil) * MIL_TO_MM, 5),
    }


def _compute_arc_segs_and_sag_mm(
    radius_mil: float,
    sweep_rad: float,
    max_sag_mm: float = POUR_ARC_MAX_SAG_MM,
    max_segs: int = POUR_ARC_MAX_SEGMENTS,
) -> tuple[int, float, bool]:
    """Return `(actual_segs, actual_sag_mm, exceeds_sag_limit)` for a circular arc under a DoS cap."""
    abs_sweep = abs(sweep_rad)
    if radius_mil <= 1e-9 or abs_sweep <= 1e-9:
        return 1, 0.0, False
    cap = max(1, int(max_segs))
    max_sag_mil = max_sag_mm / MIL_TO_MM
    if radius_mil <= max_sag_mil:
        needed = max(2, math.ceil(abs_sweep / (math.pi / 4.0)))
    else:
        sin_q = math.sqrt(min(1.0, max_sag_mil / (2.0 * radius_mil)))
        dtheta = 4.0 * math.asin(sin_q)
        needed = max(1, math.ceil(abs_sweep / max(dtheta, 1e-12)))
    actual_segs = min(needed, cap)
    step = abs_sweep / actual_segs
    actual_sag_mm = 2.0 * radius_mil * (math.sin(step * 0.25) ** 2) * MIL_TO_MM
    exceeds = needed > cap and actual_sag_mm > max_sag_mm + 1e-9
    return actual_segs, actual_sag_mm, exceeds


def _sample_arc_adaptive_mil_info(
    sx: float,
    sy: float,
    ex: float,
    ey: float,
    angle_deg: float,
    max_sag_mm: float = POUR_ARC_MAX_SAG_MM,
    max_segs: int = POUR_ARC_MAX_SEGMENTS,
    *,
    allow_over_sag: bool = False,
) -> tuple[list[tuple[float, float]] | None, float, str | None, tuple[float, float, float, float, float] | None]:
    """Discretize an EasyEDA Y-up circular arc (`angle_deg > 0` CCW) with exact sagitta tracking.

    Returns `(pts_without_start | None, chord_error_mm, error_reason | None, arc_geom | None)`
    where `arc_geom = (cx_mil, cy_mil, radius_mil, start_ang_rad, sweep_rad)`.
    When required segment count exceeds `max_segs` and actual theoretical chord height exceeds
    `max_sag_mm`, returns `pts=None` with `error_reason="arc_chord_error_exceeds_limit"` unless
    `allow_over_sag=True` (in which case it returns the capped points AND still reports both the
    true `chord_error_mm` upper bound and `error_reason="arc_chord_error_exceeds_limit"`).
    """
    if not all(math.isfinite(v) for v in (sx, sy, ex, ey, angle_deg)):
        return None, 0.0, "invalid_pour_arc", None
    if abs(angle_deg) >= 359.999:
        return None, 0.0, "invalid_pour_arc", None
    dx, dy = ex - sx, ey - sy
    chord = math.hypot(dx, dy)
    if chord < 1e-9:
        if abs(angle_deg) > 1e-3:
            return None, 0.0, "invalid_pour_arc", None
        return [(ex, ey)], 0.0, None, None
    if abs(angle_deg) < 1e-6:
        return [(ex, ey)], 0.0, None, None
    rad = math.radians(angle_deg)
    half = rad / 2.0
    sin_half = math.sin(half)
    if abs(sin_half) < 1e-9:
        return [(ex, ey)], 0.0, None, None
    radius = abs(chord / (2.0 * sin_half))
    segs, actual_sag_mm, exceeds = _compute_arc_segs_and_sag_mm(radius, rad, max_sag_mm=max_sag_mm, max_segs=max_segs)
    if exceeds and not allow_over_sag:
        return None, actual_sag_mm, "arc_chord_error_exceeds_limit", None
    midx, midy = (sx + ex) / 2.0, (sy + ey) / 2.0
    d_center = chord / (2.0 * math.tan(half))
    nx, ny = -dy / chord, dx / chord
    cx = midx + nx * d_center
    cy = midy + ny * d_center
    start_ang = math.atan2(sy - cy, sx - cx)
    out: list[tuple[float, float]] = []
    for k in range(1, segs):
        a = start_ang + rad * (k / segs)
        out.append((cx + radius * math.cos(a), cy + radius * math.sin(a)))
    out.append((ex, ey))
    err = "arc_chord_error_exceeds_limit" if exceeds else None
    return out, actual_sag_mm, err, (cx, cy, radius, start_ang, rad)


def _sample_arc_adaptive_mil(
    sx: float,
    sy: float,
    ex: float,
    ey: float,
    angle_deg: float,
    max_sag_mm: float = POUR_ARC_MAX_SAG_MM,
    max_segs: int = POUR_ARC_MAX_SEGMENTS,
) -> list[tuple[float, float]] | None:
    """Discretize an EasyEDA Y-up circular arc (`angle_deg > 0` CCW) with bounded chord-height error.

    Returns interior sampled vertices plus exact `(ex, ey)`, or `None` for invalid/ambiguous arcs
    or arcs whose chord-height error exceeds `max_sag_mm` under the `max_segs` DoS budget.
    """
    pts, _, _, _ = _sample_arc_adaptive_mil_info(
        sx, sy, ex, ey, angle_deg, max_sag_mm=max_sag_mm, max_segs=max_segs, allow_over_sag=False
    )
    return pts


def _arc_step_count(radius_mil: float, sweep_rad: float, max_sag_mm: float = POUR_ARC_MAX_SAG_MM, max_segs: int = POUR_ARC_MAX_SEGMENTS) -> int:
    segs, _, _ = _compute_arc_segs_and_sag_mm(radius_mil, sweep_rad, max_sag_mm=max_sag_mm, max_segs=max_segs)
    return segs


def _split_flat_subpaths(sub: list[Any]) -> list[list[Any]] | None:
    """Split a flat vertex stream containing delimited `M ... Z M ... Z` subpaths."""
    if not sub or not isinstance(sub, list):
        return None
    head = sub[0]
    if isinstance(head, str) and head.upper() in ("R", "CIRCLE"):
        return [sub]
    m_positions = [idx for idx, tok in enumerate(sub) if isinstance(tok, str) and tok.upper() == "M"]
    if len(m_positions) <= 1:
        return [sub]
    if m_positions[0] != 0:
        return None
    parts: list[list[Any]] = []
    for pos_i, start in enumerate(m_positions):
        end = m_positions[pos_i + 1] if pos_i + 1 < len(m_positions) else len(sub)
        chunk = sub[start:end]
        if len(chunk) < 4:
            return None
        if pos_i + 1 < len(m_positions):
            last_tok = chunk[-1]
            if not (isinstance(last_tok, str) and last_tok.upper() in ("Z", "CLOSE")):
                return None
        parts.append(chunk)
    return parts


def _signed_area_2x(pts: list[tuple[float, float]]) -> float:
    n = len(pts)
    return sum(pts[k][0] * pts[(k + 1) % n][1] - pts[(k + 1) % n][0] * pts[k][1] for k in range(n))


def _point_in_ring_even_odd_mil(px: float, py: float, pts: list[tuple[float, float]]) -> bool:
    inside = False
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        if (y1 > py) != (y2 > py):
            x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_int:
                inside = not inside
    return inside


def _point_near_ring_edge(px: float, py: float, pts: list[tuple[float, float]], tol: float = 1e-7) -> bool:
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        denom = dx * dx + dy * dy
        if denom <= 1e-18:
            if math.hypot(px - x1, py - y1) <= tol:
                return True
            continue
        t = ((px - x1) * dx + (py - y1) * dy) / denom
        if t < 0.0:
            t = 0.0
        elif t > 1.0:
            t = 1.0
        if math.hypot(px - (x1 + t * dx), py - (y1 + t * dy)) <= tol:
            return True
    return False


def _ring_contains_ring(
    outer_pts: list[tuple[float, float]],
    outer_bb: tuple[float, float, float, float],
    inner_pts: list[tuple[float, float]],
) -> bool:
    """Return True if `inner_pts` lies inside `outer_pts` (skipping boundary-touching sample points)."""
    for sx, sy in inner_pts:
        if not (outer_bb[0] <= sx <= outer_bb[2] and outer_bb[1] <= sy <= outer_bb[3]):
            return False
        if _point_near_ring_edge(sx, sy, outer_pts):
            continue
        return _point_in_ring_even_odd_mil(sx, sy, outer_pts)
    n = len(inner_pts)
    for i in range(n):
        mx = (inner_pts[i][0] + inner_pts[(i + 1) % n][0]) * 0.5
        my = (inner_pts[i][1] + inner_pts[(i + 1) % n][1]) * 0.5
        if not (outer_bb[0] <= mx <= outer_bb[2] and outer_bb[1] <= my <= outer_bb[3]):
            return False
        if _point_near_ring_edge(mx, my, outer_pts):
            continue
        return _point_in_ring_even_odd_mil(mx, my, outer_pts)
    return False


def _analyze_region_topology(rings: list[list[tuple[float, float]]]) -> dict[str, Any]:
    """Analyze nesting topology of rings in one fill item and split solid connected components.

    Each even-depth ring (0, 2, 4...) forms one independent solid copper component together with
    its direct depth-(d+1) hole children only; nested solid islands inside holes become separate
    components so DFM-04 never falsely bridges disconnected islands without physical copper.
    Also detects same-winding nested parent/child pairs where `even_odd` and `nonzero` disagree.
    """
    k = len(rings)
    if k == 0:
        return {
            "roles": [],
            "depths": [],
            "parents": [],
            "components": [],
            "island_count": 0,
            "hole_count": 0,
            "has_same_winding": False,
        }
    if k == 1:
        return {
            "roles": ["outer"],
            "depths": [0],
            "parents": [None],
            "components": [{"outer_ring_index": 0, "hole_ring_indices": [], "depth": 0}],
            "island_count": 1,
            "hole_count": 0,
            "has_same_winding": False,
        }

    meta = []
    areas_signed: dict[int, float] = {}
    for idx, pts in enumerate(rings):
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        s_area = _signed_area_2x(pts)
        areas_signed[idx] = s_area
        meta.append((abs(s_area), idx, (min(xs), min(ys), max(xs), max(ys)), pts))
    meta.sort(key=lambda item: item[0], reverse=True)

    roles = ["outer"] * k
    depths = [0] * k
    parents: list[int | None] = [None] * k
    islands = 0
    holes = 0
    has_same_winding = False

    for pos, (area_abs, idx, _bb, pts) in enumerate(meta):
        enclosing: list[int] = []
        for p_pos in range(pos):
            p_area, p_idx, p_bb, p_pts = meta[p_pos]
            if p_area <= area_abs:
                continue
            if _ring_contains_ring(p_pts, p_bb, pts):
                enclosing.append(p_idx)
        depth = len(enclosing)
        depths[idx] = depth
        if enclosing:
            # `meta` is sorted descending by area, so the last enclosing ring is the immediate parent.
            parent_idx = enclosing[-1]
            parents[idx] = parent_idx
            sa_child = areas_signed[idx]
            sa_parent = areas_signed[parent_idx]
            if abs(sa_child) > 1e-6 and abs(sa_parent) > 1e-6 and (sa_child * sa_parent) > 0.0:
                has_same_winding = True
        if depth % 2 == 0:
            roles[idx] = "outer"
            islands += 1
        else:
            roles[idx] = "hole"
            holes += 1

    hole_children: dict[int, list[int]] = {}
    for idx in range(k):
        p = parents[idx]
        if roles[idx] == "hole" and p is not None:
            hole_children.setdefault(p, []).append(idx)

    components: list[dict[str, Any]] = []
    for idx in range(k):
        if roles[idx] == "outer":
            components.append(
                {
                    "outer_ring_index": idx,
                    "hole_ring_indices": sorted(hole_children.get(idx, [])),
                    "depth": depths[idx],
                }
            )

    return {
        "roles": roles,
        "depths": depths,
        "parents": parents,
        "components": components,
        "island_count": islands,
        "hole_count": holes,
        "has_same_winding": has_same_winding,
    }


def _classify_region_ring_roles(rings_mil: list[list[tuple[float, float]]]) -> tuple[list[str], int, int]:
    """Classify each ring in a fill region as `'outer'` (even depth) or `'hole'` (odd depth)."""
    topo = _analyze_region_topology(rings_mil)
    return topo["roles"], topo["island_count"], topo["hole_count"]


def _parse_pour_fill_ring_mil(path: list[Any]) -> tuple[list[tuple[float, float]] | None, str | None, float]:
    """Parse one `POURED.pourFill` ring (already scaled 10x to mil) with bounded chord error.

    Returns `(pts_mil | None, error_reason | None, max_chord_error_mm)`.
    """
    if not path or not isinstance(path, list):
        return None, "malformed_pour_subpath", 0.0
    head = path[0]
    if head == "R":
        if len(path) not in (5, 6, 7) or not all(_is_finite_num(v) for v in path[1:]):
            return None, "unsupported_poured_fill_path", 0.0
        x, y, w, h = float(path[1]), float(path[2]), float(path[3]), float(path[4])
        if w <= 0.0 or h <= 0.0:
            return None, "unsupported_poured_fill_path", 0.0
        rot = float(path[5]) if len(path) >= 6 else 0.0
        radius = float(path[6]) if len(path) >= 7 else 0.0
        if radius < 0.0:
            return None, "unsupported_poured_fill_path", 0.0
        # Reference renderer `geom.ts:30,81-86` does not scale item[6] and ignores rot/radius on R.
        if abs(rot) > 1e-6 or abs(radius) > 1e-6:
            return None, "ambiguous_pour_rect_params", 0.0
        pts = _sample_rounded_rect_points(x, y, w, h, 0.0, 0.0, corner_steps=1)
        if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-6:
            pts.pop()
        if not _is_simple_closed_polygon(pts):
            return None, "self_intersecting_or_degenerate_pour_ring", 0.0
        return pts, None, 0.0
    if head == "CIRCLE":
        if len(path) != 4 or not all(_is_finite_num(v) for v in path[1:4]):
            return None, "unsupported_poured_fill_path", 0.0
        cx, cy, r = float(path[1]), float(path[2]), float(path[3])
        if r <= 1e-6:
            return None, "unsupported_poured_fill_path", 0.0
        raw_steps, sag_mm, exceeds = _compute_arc_segs_and_sag_mm(
            r, 2.0 * math.pi, max_segs=POUR_ARC_MAX_SEGMENTS * 2
        )
        if exceeds:
            return None, "arc_chord_error_exceeds_limit", sag_mm
        steps = max(12, raw_steps)
        actual_sag_mm = 2.0 * r * (math.sin((2.0 * math.pi / steps) * 0.25) ** 2) * MIL_TO_MM
        pts = [
            (cx + r * math.cos(2.0 * math.pi * k / steps), cy + r * math.sin(2.0 * math.pi * k / steps))
            for k in range(steps)
        ]
        if not _is_simple_closed_polygon(pts):
            return None, "self_intersecting_or_degenerate_pour_ring", actual_sag_mm
        return pts, None, actual_sag_mm

    raw_pts: list[tuple[float, float]] = []
    first_pt: tuple[float, float] | None = None
    last_pt: tuple[float, float] | None = None
    max_sag_mm = 0.0
    i = 0
    n = len(path)
    mode = "L"
    saw_move = False
    saw_close = False
    expect_coord = False
    while i < n:
        tok = path[i]
        if isinstance(tok, str):
            up = tok.upper()
            if up == "M":
                if saw_move or raw_pts or saw_close:
                    return None, "unsupported_poured_fill_path", max_sag_mm
                saw_move = True
                expect_coord = True
                mode = "L"
                i += 1
                continue
            if up in ("Z", "CLOSE"):
                if saw_close or not raw_pts or expect_coord:
                    return None, "unsupported_poured_fill_path", max_sag_mm
                saw_close = True
                i += 1
                continue
            if up == "L":
                if saw_close or not raw_pts or expect_coord:
                    return None, "unsupported_poured_fill_path", max_sag_mm
                mode = "L"
                expect_coord = True
                i += 1
                continue
            if up in ("ARC", "CARC"):
                if saw_close or not raw_pts or expect_coord:
                    return None, "invalid_pour_arc", max_sag_mm
                mode = up
                expect_coord = True
                i += 1
                continue
            return None, "unsupported_pour_opcode", max_sag_mm
        if saw_close:
            return None, "unsupported_poured_fill_path", max_sag_mm
        if mode in ("ARC", "CARC"):
            if i + 2 >= n or not all(_is_finite_num(path[j]) for j in (i, i + 1, i + 2)) or last_pt is None:
                return None, "invalid_pour_arc", max_sag_mm
            angle_deg, ex, ey = float(path[i]), float(path[i + 1]), float(path[i + 2])
            arc_pts, arc_sag_mm, arc_err, _ = _sample_arc_adaptive_mil_info(
                last_pt[0], last_pt[1], ex, ey, angle_deg
            )
            if arc_sag_mm > max_sag_mm:
                max_sag_mm = arc_sag_mm
            if arc_pts is None:
                return None, arc_err or "invalid_pour_arc", max_sag_mm
            raw_pts.extend(arc_pts)
            last_pt = (ex, ey)
            expect_coord = False
            mode = "L"
            i += 3
            continue
        if i + 1 >= n or not _is_finite_num(path[i]) or not _is_finite_num(path[i + 1]):
            return None, "unsupported_poured_fill_path", max_sag_mm
        pt = (float(path[i]), float(path[i + 1]))
        if first_pt is None:
            first_pt = pt
        last_pt = pt
        raw_pts.append(pt)
        expect_coord = False
        i += 2

    if expect_coord or first_pt is None or last_pt is None:
        return None, "unsupported_poured_fill_path", max_sag_mm
    is_closed = saw_close or (math.hypot(first_pt[0] - last_pt[0], first_pt[1] - last_pt[1]) <= POUR_CLOSURE_TOL_MIL)
    if not is_closed:
        return None, "unclosed_pour_ring", max_sag_mm

    pts: list[tuple[float, float]] = []
    for pt in raw_pts:
        if not pts or math.hypot(pt[0] - pts[-1][0], pt[1] - pts[-1][1]) > 1e-6:
            pts.append(pt)
    if len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-6:
        pts.pop()
    if not _is_simple_closed_polygon(pts):
        return None, "self_intersecting_or_degenerate_pour_ring", max_sag_mm
    return pts, None, max_sag_mm


def _parse_pour_stroke_segments_mil(
    path: list[Any],
) -> tuple[list[tuple[float, float, float, float]] | None, bool, str | None, float]:
    """Parse one `POURED.pourFill` stroke-only (`fill: false`) path already scaled 10x to mil.

    Supports open/closed `M`/`L`/`ARC`/`CARC`/`Z` strokes (e.g. thermal relief spokes and border wrap).
    Returns `(segments_mil, has_arc, error_reason | None, max_chord_error_mm)`.
    """
    if not path or not isinstance(path, list):
        return None, False, "unsupported_pour_stroke_path", 0.0
    segs: list[tuple[float, float, float, float]] = []
    first_pt: tuple[float, float] | None = None
    last_pt: tuple[float, float] | None = None
    max_sag_mm = 0.0
    i = 0
    n = len(path)
    mode = "L"
    saw_move = False
    saw_close = False
    expect_coord = False
    has_arc = False
    while i < n:
        tok = path[i]
        if isinstance(tok, str):
            up = tok.upper()
            if up == "M":
                if saw_move or last_pt is not None or saw_close:
                    return None, has_arc, "unsupported_pour_stroke_path", max_sag_mm
                saw_move = True
                expect_coord = True
                mode = "L"
                i += 1
                continue
            if up == "L":
                if saw_close or last_pt is None or expect_coord:
                    return None, has_arc, "unsupported_pour_stroke_path", max_sag_mm
                mode = "L"
                expect_coord = True
                i += 1
                continue
            if up in ("ARC", "CARC"):
                if saw_close or last_pt is None or expect_coord:
                    return None, has_arc, "invalid_pour_arc", max_sag_mm
                has_arc = True
                mode = up
                expect_coord = True
                i += 1
                continue
            if up in ("Z", "CLOSE"):
                if saw_close or first_pt is None or last_pt is None or expect_coord:
                    return None, has_arc, "unsupported_pour_stroke_path", max_sag_mm
                if math.hypot(first_pt[0] - last_pt[0], first_pt[1] - last_pt[1]) > 1e-6:
                    segs.append((last_pt[0], last_pt[1], first_pt[0], first_pt[1]))
                last_pt = first_pt
                saw_close = True
                i += 1
                continue
            return None, has_arc, "unsupported_pour_opcode", max_sag_mm
        if saw_close:
            return None, has_arc, "unsupported_pour_stroke_path", max_sag_mm
        if mode in ("ARC", "CARC"):
            if i + 2 >= n or not all(_is_finite_num(path[j]) for j in (i, i + 1, i + 2)) or last_pt is None:
                return None, has_arc, "invalid_pour_arc", max_sag_mm
            angle_deg, ex, ey = float(path[i]), float(path[i + 1]), float(path[i + 2])
            arc_pts, arc_sag_mm, arc_err, _ = _sample_arc_adaptive_mil_info(
                last_pt[0], last_pt[1], ex, ey, angle_deg
            )
            if arc_sag_mm > max_sag_mm:
                max_sag_mm = arc_sag_mm
            if arc_pts is None:
                return None, has_arc, arc_err or "invalid_pour_arc", max_sag_mm
            prev = last_pt
            for nxt in arc_pts:
                if math.hypot(nxt[0] - prev[0], nxt[1] - prev[1]) > 1e-6:
                    segs.append((prev[0], prev[1], nxt[0], nxt[1]))
                prev = nxt
            last_pt = (ex, ey)
            expect_coord = False
            mode = "L"
            i += 3
            continue
        if i + 1 >= n or not _is_finite_num(path[i]) or not _is_finite_num(path[i + 1]):
            return None, has_arc, "unsupported_pour_stroke_path", max_sag_mm
        pt = (float(path[i]), float(path[i + 1]))
        if first_pt is None:
            first_pt = pt
        elif last_pt is not None and math.hypot(pt[0] - last_pt[0], pt[1] - last_pt[1]) > 1e-6:
            segs.append((last_pt[0], last_pt[1], pt[0], pt[1]))
        last_pt = pt
        expect_coord = False
        i += 2
    if expect_coord or first_pt is None:
        return None, has_arc, "unsupported_pour_stroke_path", max_sag_mm
    return segs, has_arc, None, max_sag_mm


def _extract_poured_fill_geometry_mm(
    layer_id: int,
    pour_id: str,
    pour_data: dict[str, Any],
    poured_data: dict[str, Any],
) -> dict[str, Any]:
    """Extract real etched copper fill geometry from `POURED.pourFill` (linked by parent `POUR` ID).

    Per `easyeda-viewer` (`src/core/render/pcb.ts` L796-816, L1595-1623 and `geom.ts` L26-46, L155-163):
    - `POUR.path` is only the design boundary rectangle/polygon; actual poured copper with cutouts
      and island removal lives in `POURED.pourFill`.
    - `pourFill` coordinates are in 0.1x PCB doc units and MUST be multiplied by 10 before mil->mm.
    - Stroke-only entries (`fill: false`) are border-wrap strokes (包边), not solid filled polygons.
    - `ARC` / `CARC` (`angleDeg, endX, endY`, CCW positive in Y-up doc coords) are discretized with
      bounded chord-height error (`<= 0.005 mm`, capped per arc to prevent pathological DoS).
    - Multiple `fill != false` items become independent regions; within each region, nesting
      topology decomposes every even-depth outer ring + its direct depth-(d+1) holes into a
      separate solid copper component so disconnected islands (or nested islands inside holes)
      never share a single Union-Find node. Opposite winding agrees between `even_odd` and
      `easyeda-viewer`'s `nonzero` (`pcb.ts:1620`); same-winding nested rings, `R` items with
      nonzero rotation/corner radius (`geom.ts:30,81-86`), explicit `strokeWidth > 0` on filled
      entries (`pcb.ts:1613-1622`; note `fill` entries with `strokeWidth=0` keep polygon status
      even when the parent pour defines border-wrap `fineness`), and arcs exceeding the
      `POUR_ARC_MAX_SAG_MM` budget under the DoS segment cap all fail closed with
      `geometry_status="unknown"`.
    """
    pour_fill = poured_data.get("pourFill")
    if not isinstance(pour_fill, list):
        return {
            "layer_id": layer_id,
            "pour_id": pour_id,
            "source": "poured_fill",
            "geometry_status": "unknown",
            "reason": "invalid_pour_fill",
            "fill_rule": "even_odd",
            "regions_mm": [],
            "polygons_mm": [],
            "island_count": 0,
            "hole_count": 0,
            "subpath_count": 0,
            "has_arc": False,
            "chord_error_mm": 0.0,
            **_bbox_from_points_mm([]),
        }

    fill_subpaths_total = 0
    has_bad_subpath = False
    bad_reason: str | None = None
    has_arc = False
    max_chord_error_mm = 0.0
    all_pts_mil: list[tuple[float, float]] = []
    regions_mm: list[dict[str, Any]] = []
    stroke_segments_mm: list[dict[str, Any]] = []
    single_ring_polys_mm: list[list[list[float]]] = []
    total_islands = 0
    total_holes = 0

    non_solid = _is_non_solid_pour_type(pour_data)

    for pf in pour_fill:
        if not isinstance(pf, dict):
            has_bad_subpath = True
            bad_reason = bad_reason or "malformed_pour_subpath"
            continue
        raw_fill = pf.get("fill")
        if not isinstance(raw_fill, bool):
            has_bad_subpath = True
            bad_reason = bad_reason or "invalid_pour_fill_flag"
            continue
        sw_val = 0.0
        if "strokeWidth" in pf and pf["strokeWidth"] is not None:
            raw_sw = pf.get("strokeWidth")
            if not _is_finite_num(raw_sw) or float(raw_sw) < 0.0:
                has_bad_subpath = True
                bad_reason = bad_reason or "invalid_pour_stroke_width"
                continue
            sw_val = float(raw_sw)
        if raw_fill is False:
            # Per easyeda-viewer `pcb.ts` L1607-1623, `fill: false, strokeWidth > 0` entries in a live
            # `POURED` record are thermal relief spokes / border-wrap copper (strokeWidth is 0.1x mil).
            if sw_val > 0.0 and not non_solid:
                sw_mm = sw_val * 10.0 * MIL_TO_MM
                raw_spath = pf.get("path")
                if not isinstance(raw_spath, list) or not raw_spath:
                    has_bad_subpath = True
                    bad_reason = bad_reason or "malformed_pour_subpath"
                    continue
                s_subs = raw_spath if isinstance(raw_spath[0], list) else [raw_spath]
                for s_sub in s_subs:
                    s_scaled = _scale_path_item(s_sub, 10.0) if isinstance(s_sub, list) and s_sub else None
                    if s_scaled is None:
                        has_bad_subpath = True
                        bad_reason = bad_reason or "malformed_pour_subpath"
                        continue
                    s_segs, s_arc, s_err, s_sag_mm = _parse_pour_stroke_segments_mil(s_scaled)
                    if s_arc:
                        has_arc = True
                    if s_sag_mm > max_chord_error_mm:
                        max_chord_error_mm = s_sag_mm
                    if s_segs is None:
                        has_bad_subpath = True
                        bad_reason = bad_reason or s_err or "unsupported_pour_stroke_path"
                        continue
                    for sx1, sy1, sx2, sy2 in s_segs:
                        stroke_segments_mm.append(
                            {
                                "layer_id": layer_id,
                                "x1_mm": round(sx1 * MIL_TO_MM, 5),
                                "y1_mm": round(sy1 * MIL_TO_MM, 5),
                                "x2_mm": round(sx2 * MIL_TO_MM, 5),
                                "y2_mm": round(sy2 * MIL_TO_MM, 5),
                                "width_mm": round(sw_mm, 5),
                                "kind": "pour_spoke",
                            }
                        )
            continue
        if sw_val > 0.0 and not non_solid:
            # Explicit strokeWidth > 0 on a filled region widens copper in `pcb.ts:1613-1622`.
            has_bad_subpath = True
            bad_reason = bad_reason or "ambiguous_pour_fill_stroke_width"
            continue
        raw_path = pf.get("path")
        if not isinstance(raw_path, list) or not raw_path:
            has_bad_subpath = True
            bad_reason = bad_reason or "malformed_pour_subpath"
            continue
        subs = raw_path if isinstance(raw_path[0], list) else [raw_path]
        region_rings_mil: list[list[tuple[float, float]]] = []
        for sub in subs:
            if not isinstance(sub, list) or not sub:
                has_bad_subpath = True
                bad_reason = bad_reason or "malformed_pour_subpath"
                continue
            scaled = _scale_path_item(sub, 10.0)
            if scaled is None:
                has_bad_subpath = True
                bad_reason = bad_reason or "malformed_pour_subpath"
                continue
            for tok in scaled:
                if isinstance(tok, str) and tok.upper() in ("ARC", "CARC"):
                    has_arc = True
            split_subs = _split_flat_subpaths(scaled)
            if split_subs is None:
                has_bad_subpath = True
                bad_reason = bad_reason or "unsupported_poured_fill_path"
                continue
            for piece in split_subs:
                fill_subpaths_total += 1
                all_pts_mil.extend(_points_from_single_path(piece))
                if non_solid:
                    continue
                ring_mil, err, ring_sag_mm = _parse_pour_fill_ring_mil(piece)
                if ring_sag_mm > max_chord_error_mm:
                    max_chord_error_mm = ring_sag_mm
                if ring_mil is None:
                    has_bad_subpath = True
                    bad_reason = bad_reason or err or "unsupported_poured_fill_path"
                    continue
                region_rings_mil.append(ring_mil)

        if not non_solid and region_rings_mil:
            topo = _analyze_region_topology(region_rings_mil)
            if topo["has_same_winding"]:
                has_bad_subpath = True
                bad_reason = bad_reason or "ambiguous_fill_rule_same_winding"
                continue
            roles = topo["roles"]
            r_islands = topo["island_count"]
            r_holes = topo["hole_count"]
            total_islands += r_islands
            total_holes += r_holes
            rings_mm: list[list[list[float]]] = []
            r_minx = float("inf")
            r_miny = float("inf")
            r_maxx = float("-inf")
            r_maxy = float("-inf")
            for ring_mil in region_rings_mil:
                ring_mm = [[round(x * MIL_TO_MM, 5), round(y * MIL_TO_MM, 5)] for x, y in ring_mil]
                rings_mm.append(ring_mm)
                for px, py in ring_mm:
                    if px < r_minx:
                        r_minx = px
                    if py < r_miny:
                        r_miny = py
                    if px > r_maxx:
                        r_maxx = px
                    if py > r_maxy:
                        r_maxy = py
            regions_mm.append(
                {
                    "fill_rule": "even_odd",
                    "rings_mm": rings_mm,
                    "ring_roles": roles,
                    "ring_depths": topo["depths"],
                    "ring_parents": topo["parents"],
                    "components": topo["components"],
                    "island_count": r_islands,
                    "hole_count": r_holes,
                    "min_x_mm": r_minx,
                    "min_y_mm": r_miny,
                    "max_x_mm": r_maxx,
                    "max_y_mm": r_maxy,
                }
            )
            if len(rings_mm) == 1:
                single_ring_polys_mm.append(rings_mm[0])

    bbox = _bbox_from_points_mm(all_pts_mil)
    meta = {
        "layer_id": layer_id,
        "pour_id": pour_id,
        "source": "poured_fill",
        "fill_rule": "even_odd",
        "subpath_count": fill_subpaths_total,
        "has_arc": has_arc,
        "chord_error_mm": round(max_chord_error_mm, 6),
    }

    if non_solid:
        return {
            **meta,
            "geometry_status": "unknown",
            "reason": "non_solid_pour_type",
            "regions_mm": [],
            "polygons_mm": [],
            "island_count": 0,
            "hole_count": 0,
            **bbox,
        }
    if fill_subpaths_total == 0:
        reason = bad_reason if has_bad_subpath else "empty_or_stroke_only_pour_fill"
        return {
            **meta,
            "geometry_status": "unknown",
            "reason": reason or "empty_or_stroke_only_pour_fill",
            "regions_mm": [],
            "polygons_mm": [],
            "island_count": 0,
            "hole_count": 0,
            **bbox,
        }
    if has_bad_subpath or not regions_mm:
        return {
            **meta,
            "geometry_status": "unknown",
            "reason": bad_reason or "malformed_pour_subpath",
            "regions_mm": [],
            "polygons_mm": [],
            "island_count": 0,
            "hole_count": 0,
            **bbox,
        }

    return {
        **meta,
        "geometry_status": "polygon",
        "reason": None,
        "regions_mm": regions_mm,
        "stroke_segments_mm": stroke_segments_mm,
        # Populate legacy `polygons_mm` only when every region is a simple hole-free single ring
        # so naive legacy consumers never mistake an anti-pad hole ring for solid copper.
        "polygons_mm": single_ring_polys_mm if total_holes == 0 else [],
        "island_count": total_islands,
        "hole_count": total_holes,
        "min_x_mm": min(r["min_x_mm"] for r in regions_mm),
        "min_y_mm": min(r["min_y_mm"] for r in regions_mm),
        "max_x_mm": max(r["max_x_mm"] for r in regions_mm),
        "max_y_mm": max(r["max_y_mm"] for r in regions_mm),
    }


def _extract_pour_geometry_mm(layer_id: int, d: dict[str, Any], pour_id: str = "") -> dict[str, Any] | None:
    """Extract copper pour boundary geometry conservatively when no `POURED` record exists.

    Only single simple solid closed paths (`R`, `CIRCLE`, or straight-segment polygons without holes,
    curves, trailing tokens, or self-intersections) yield `geometry_status="polygon"`.
    """
    base_meta = {"layer_id": layer_id, "pour_id": pour_id, "source": "pour_boundary_unpoured"}
    if _is_non_solid_pour_type(d):
        return {
            **base_meta,
            "geometry_status": "unknown",
            "reason": "non_solid_pour_type",
            "polygons_mm": [],
            "subpath_count": 0,
            "has_arc": False,
            **_bbox_from_points_mm([]),
        }

    path = d.get("path")
    has_void_keys = any(bool(d.get(k)) for k in ("cutout", "cutouts", "holes", "islands"))

    sub_paths: list[list[Any]] = []
    malformed_subpath = False
    if isinstance(path, list) and path:
        if isinstance(path[0], list):
            for s in path:
                if isinstance(s, list) and s:
                    sub_paths.append(s)
                else:
                    malformed_subpath = True
        else:
            sub_paths = [path]

    if not sub_paths:
        return {
            **base_meta,
            "geometry_status": "unknown",
            "reason": "malformed_pour_subpath" if malformed_subpath else "missing_pour_path",
            "polygons_mm": [],
            "subpath_count": 0,
            "has_arc": False,
            **_bbox_from_points_mm([]),
        }

    # Compute bbox conservatively even when exact topology is unknown.
    all_pts: list[tuple[float, float]] = []
    has_arc = False
    for sub in sub_paths:
        all_pts.extend(_points_from_single_path(sub))
        if any(isinstance(tok, str) and tok.upper() in ("ARC", "CARC") for tok in sub):
            has_arc = True
    bbox = _bbox_from_points_mm(all_pts)
    meta = {**base_meta, "subpath_count": len(sub_paths), "has_arc": has_arc}

    if malformed_subpath:
        return {**meta, "geometry_status": "unknown", "reason": "malformed_pour_subpath", "polygons_mm": [], **bbox}

    if len(sub_paths) != 1 or has_void_keys:
        return {
            **meta,
            "geometry_status": "unknown",
            "reason": "multi_subpath_or_void_pour" if len(sub_paths) != 1 else "pour_has_cutout_metadata",
            "polygons_mm": [],
            **bbox,
        }

    # Also detect flat multi-subpath streams inside a single path array (e.g. ["M", ..., "Z", "M", ..., "Z"]).
    str_ops = [tok.upper() for tok in sub_paths[0] if isinstance(tok, str)]
    if str_ops.count("M") > 1 or any(op in ("Z", "CLOSE") for op in str_ops[:-1]):
        return {
            **meta,
            "geometry_status": "unknown",
            "reason": "multi_subpath_or_void_pour",
            "polygons_mm": [],
            **bbox,
        }

    poly_mil, poly_err = _polygon_from_single_path_mil_ex(sub_paths[0])
    if poly_mil is None:
        return {
            **meta,
            "geometry_status": "unknown",
            "reason": poly_err or "unsupported_pour_path",
            "polygons_mm": [],
            **bbox,
        }

    poly_mm = [[round(x * MIL_TO_MM, 5), round(y * MIL_TO_MM, 5)] for x, y in poly_mil]
    xs = [p[0] for p in poly_mm]
    ys = [p[1] for p in poly_mm]
    return {
        **meta,
        "geometry_status": "polygon",
        "reason": None,
        "polygons_mm": [poly_mm],
        "min_x_mm": min(xs),
        "min_y_mm": min(ys),
        "max_x_mm": max(xs),
        "max_y_mm": max(ys),
    }


def _transform_pad_geometry(
    designator: str,
    comp_data: dict[str, Any],
    comp_layer_id: int | None,
    pad: dict[str, Any],
    net_name: str,
    fitted: bool = True,
    fp_origin_x: float = 0.0,
    fp_origin_y: float = 0.0,
) -> dict[str, Any] | None:
    """Compute world-space pad center, rotated dimensions, and AABB in mm.

    Matches EasyEDA Pro doc coordinates verified against easyeda-viewer
    (`src/core/render/pcb.ts` L190-206 and L1210-1221):
    - `padOffsetX`/`padOffsetY` and `relativeAngle` belong to the drill hole,
      NOT the copper pad center or rotation.
    - Bottom-side placement (`comp_layer_id == 2`) applies `R(comp_angle) * M_y`
      (mirror local Y first, then rotate by `comp_angle`) for both SMD and THT pads;
      THT pads keep `effective_layer = 12`.
    """
    comp_x = comp_data.get("x")
    comp_y = comp_data.get("y")
    if not isinstance(comp_x, (int, float)) or not isinstance(comp_y, (int, float)):
        return None
    comp_angle = float(comp_data.get("angle") or 0.0)
    # Subtract the embedded footprint CANVAS origin before mirroring/rotating, matching
    # `easyeda-viewer/src/core/render/pcb.ts` L1069 (`P(centerX, centerY, fxf)`).
    lx = float(pad.get("centerX") or 0.0) - fp_origin_x
    ly = float(pad.get("centerY") or 0.0) - fp_origin_y

    pad_layer = pad.get("layerId")
    pad_layer_int: int | None = None
    if isinstance(pad_layer, int) and not isinstance(pad_layer, bool):
        pad_layer_int = pad_layer
    elif isinstance(pad_layer, str) and pad_layer.isdigit():
        pad_layer_int = int(pad_layer)

    raw_plated = pad.get("plated")
    plated_bool = True if raw_plated is None else bool(raw_plated)

    hole = pad.get("hole")
    has_hole = False
    if isinstance(hole, dict):
        has_hole = float(hole.get("width") or 0) > 0 or float(hole.get("height") or 0) > 0
    elif isinstance(hole, list) and len(hole) >= 2:
        try:
            has_hole = float(hole[1]) > 0
        except (TypeError, ValueError):
            has_hole = False
    is_tht = pad_layer_int == 12 or has_hole
    is_bottom = comp_layer_id == 2

    # Bottom-side placement applies R(comp_angle) * M_y (flip local Y first, then rotate).
    if is_bottom:
        ly = -ly
    # Preserve raw pad layer attributes (e.g. explicit layer 2 or inner layers 15..46);
    # only remap face-up top-side layer 1 onto bottom layer 2 for bottom-mounted components
    # (mirrors `easyeda-viewer/src/core/render/pcb.ts` L1236-1248).
    if is_tht:
        effective_layer = 12
    elif pad_layer_int is not None:
        effective_layer = 2 if (is_bottom and pad_layer_int == 1) else pad_layer_int
    else:
        effective_layer = 2 if is_bottom else 1

    ang_rad = math.radians(comp_angle)
    ca, sa = math.cos(ang_rad), math.sin(ang_rad)
    wx_mil = float(comp_x) + lx * ca - ly * sa
    wy_mil = float(comp_y) + lx * sa + ly * ca

    dp = pad.get("defaultPad") if isinstance(pad.get("defaultPad"), dict) else {}
    ptype = str(dp.get("padType") or "RECT").upper()
    pw_mil = abs(float(dp.get("width") or 0.0))
    ph_mil = abs(float(dp.get("height") or 0.0))
    pad_angle = float(pad.get("padAngle") or 0.0)
    # Under R(comp_angle) * M_y, local pad rotation flips sign before comp_angle is applied.
    pad_rot = (comp_angle - pad_angle) if is_bottom else (comp_angle + pad_angle)

    prad = math.radians(pad_rot)
    pca, psa = abs(math.cos(prad)), abs(math.sin(prad))
    hx_mil = (pw_mil / 2.0) * pca + (ph_mil / 2.0) * psa
    hy_mil = (pw_mil / 2.0) * psa + (ph_mil / 2.0) * pca

    cx_mm = wx_mil * MIL_TO_MM
    cy_mm = wy_mil * MIL_TO_MM
    hx_mm = hx_mil * MIL_TO_MM
    hy_mm = hy_mil * MIL_TO_MM
    pnum = str(pad.get("num") or "").strip()

    # Shape classification aligned with EasyEDA Pro / easyeda-viewer (`pcb.ts`) copper semantics:
    # equal w/h ELLIPSE/CIRCLE/ROUND is a circle; OVAL and w != h ELLIPSE are half-circle-cap
    # stadium (oblong / "oval") pads, never pointed mathematical ellipses. Keep raw_pad_type for provenance.
    is_circle = ptype in ("ELLIPSE", "CIRCLE", "ROUND") and abs(pw_mil - ph_mil) <= 1e-3 and pw_mil > 0
    if is_circle:
        shape = "circle"
        geometry_approx = "exact"
    elif ptype in ("OVAL", "ELLIPSE") and pw_mil > 0 and ph_mil > 0:
        shape = "oval"
        geometry_approx = "exact"
    elif ptype in ("RECT", "SQUARE"):
        shape = "rect"
        geometry_approx = "exact"
    else:
        shape = "rect"
        geometry_approx = "rotated_rect_bbox_conservative"
    return {
        "designator": designator,
        "pad_num": pnum,
        "pin_id": f"{designator}.{pnum}" if pnum else designator,
        "net": net_name,
        "layer_id": effective_layer,
        "raw_layer_id": pad_layer_int,
        "plated": plated_bool,
        "is_tht": is_tht,
        "fitted": fitted,
        "shape": shape,
        "raw_pad_type": ptype,
        "geometry_approx": geometry_approx,
        "cx_mm": round(cx_mm, 5),
        "cy_mm": round(cy_mm, 5),
        "width_mm": round(pw_mil * MIL_TO_MM, 5),
        "height_mm": round(ph_mil * MIL_TO_MM, 5),
        "rot_deg": round(pad_rot % 360.0, 3),
        "radius_mm": round((pw_mil / 2.0) * MIL_TO_MM, 5) if is_circle else None,
        "min_x_mm": round(cx_mm - hx_mm, 5),
        "min_y_mm": round(cy_mm - hy_mm, 5),
        "max_x_mm": round(cx_mm + hx_mm, 5),
        "max_y_mm": round(cy_mm + hy_mm, 5),
    }


def _extract_outline_bbox_mm(active_recs: list[dict[str, Any]]) -> tuple[float | None, float | None, str]:
    """Compute exact analytic board outline width & height in mm from layer 11 primitives."""
    res = _extract_layer11_outline(active_recs)
    return res["raw_width_mm"], res["raw_height_mm"], res["outline_source"]


def _calibrate_thickness_mm(active_recs: list[dict[str, Any]]) -> tuple[float | None, str]:
    """Sum LAYER_PHYS thicknesses with per-layer unit conversion and strict validation."""
    entries: list[tuple[int | None, float, str, str | None]] = []
    for rec in active_recs:
        if rec["type"] != "LAYER_PHYS":
            continue
        d = rec["data"]
        if not isinstance(d, dict):
            continue
        th = d.get("thickness")
        if th is None or (isinstance(th, (int, float)) and not isinstance(th, bool) and th == 0):
            continue
        if not _is_finite_num(th) or float(th) < 0.0:
            return None, f"invalid_layer_phys_thickness:{th!r}"
        raw_unit = d.get("thicknessUnit")
        if raw_unit is None:
            raw_unit = d.get("unit")
        layer_unit: str | None = None
        if raw_unit is not None:
            if not isinstance(raw_unit, str) or raw_unit.strip().lower() not in LAYER_PHYS_UNIT_TO_MM:
                return None, f"invalid_layer_phys_unit:{raw_unit!r}"
            layer_unit = raw_unit.strip().lower()
        lid = _extract_layer_id(rec["id_val"], d)
        mat = str(d.get("material") or "").upper()
        entries.append((lid, float(th), mat, layer_unit))

    if not entries:
        return None, "missing_layer_phys"

    explicit_units = {u for _, _, _, u in entries if u is not None}
    has_implicit = any(u is None for _, _, _, u in entries)
    if explicit_units and has_implicit:
        return None, "mixed_explicit_and_implicit_layer_phys_units"

    if explicit_units:
        total_mm = sum(v * LAYER_PHYS_UNIT_TO_MM[u] for _, v, _, u in entries if u is not None)
        if not math.isfinite(total_mm) or total_mm <= 0.0:
            return None, "invalid_layer_phys_total"
        if len(explicit_units) == 1:
            only_unit = next(iter(explicit_units))
            return round(total_mm, 3), f"layer_phys_explicit_{only_unit}"
        return round(total_mm, 3), "layer_phys_explicit_mixed"

    total_raw = sum(v for _, v, _, _ in entries)
    copper_vals = [v for lid, v, mat, _ in entries if lid in (1, 2, *range(15, 47)) or mat == "COPPER"]
    # Auto-calibrate when all records omit explicit units:
    # Real EasyEDA Pro .epcb2 files store thickness in mil (1.6 mm = 62.994 mil; 1oz copper = 1.378 mil).
    # V4 0.1 mm-scaled records store thickness in 0.1 mm tenths (1.6 mm = 16.0; 1oz copper = 0.35).
    max_copper = max(copper_vals) if copper_vals else 0.0
    if 3.0 <= total_raw <= 26.0 and max_copper <= 0.8:
        return round(total_raw * 0.1, 3), "layer_phys_0.1mm_scaled"
    return round(total_raw * MIL_TO_MM, 3), "layer_phys_mil_to_mm"


def _analyze_footprint_geometry(pads: list[dict[str, Any]], fp_title: str, dev_title: str) -> dict[str, Any]:
    """Analyze footprint pads to determine SMD/THT, pitch, BGA pad size, and hole count."""
    smd_pads = 0
    tht_pads = 0
    pad_centers_mm: list[tuple[float, float]] = []
    round_pad_diams_mm: list[float] = []

    for pad in pads:
        if not isinstance(pad, dict):
            continue
        lid = pad.get("layerId")
        hole = pad.get("hole")
        has_hole = False
        if isinstance(hole, dict):
            hw = float(hole.get("width") or 0)
            hh = float(hole.get("height") or 0)
            if hw > 0 or hh > 0:
                has_hole = True
        elif isinstance(hole, list) and len(hole) >= 2:
            # Older array format ["ROUND", diam, ...]
            try:
                if float(hole[1]) > 0:
                    has_hole = True
            except (TypeError, ValueError):
                pass

        if lid == 12 or has_hole:
            tht_pads += 1
        else:
            smd_pads += 1

        cx = pad.get("centerX")
        cy = pad.get("centerY")
        if isinstance(cx, (int, float)) and isinstance(cy, (int, float)):
            pad_centers_mm.append((float(cx) * MIL_TO_MM, float(cy) * MIL_TO_MM))

        dp = pad.get("defaultPad")
        if isinstance(dp, dict):
            ptype = str(dp.get("padType") or "").upper()
            pw = float(dp.get("width") or 0) * MIL_TO_MM
            ph = float(dp.get("height") or 0) * MIL_TO_MM
            if ptype in ("ELLIPSE", "CIRCLE", "ROUND") and pw > 0:
                round_pad_diams_mm.append(min(pw, ph) if ph > 0 else pw)

    # Compute minimum center-to-center pitch between distinct pads.
    min_pitch_mm: float | None = None
    if len(pad_centers_mm) >= 2:
        for i in range(len(pad_centers_mm)):
            x1, y1 = pad_centers_mm[i]
            for j in range(i + 1, len(pad_centers_mm)):
                x2, y2 = pad_centers_mm[j]
                dist = math.hypot(x2 - x1, y2 - y1)
                if dist > 0.05:  # ignore duplicated overlapping pad records
                    if min_pitch_mm is None or dist < min_pitch_mm:
                        min_pitch_mm = dist

    combined_name = f"{fp_title} {dev_title}".upper()
    # BGA detection: explicit name OR 2D grid of >= 9 round SMD pads (>= 3 distinct X and >= 3 distinct Y).
    distinct_x = len({round(x, 2) for x, _ in pad_centers_mm})
    distinct_y = len({round(y, 2) for _, y in pad_centers_mm})
    is_bga = any(h in combined_name for h in BGA_HINTS) or (
        smd_pads >= 9 and tht_pads == 0 and len(round_pad_diams_mm) >= 9 and distinct_x >= 3 and distinct_y >= 3
    )

    return {
        "pad_count": len(pads),
        "smd_pad_count": smd_pads,
        "tht_pad_count": tht_pads,
        "min_pitch_mm": round(min_pitch_mm, 4) if min_pitch_mm is not None else None,
        "is_bga": is_bga,
        "min_bga_pad_mm": round(min(round_pad_diams_mm), 4) if (is_bga and round_pad_diams_mm) else None,
    }


_VALID_ADD_INTO_BOM_VALUES: frozenset[str] = frozenset(
    {"no", "false", "0", "否", "yes", "true", "1", "是"}
)


def _is_attr_present(val: Any) -> bool:
    """Return True when an attribute value is explicitly supplied (False and 0 count as present)."""
    if val is None:
        return False
    if isinstance(val, str):
        return bool(val.strip())
    return True


def _normalize_add_into_bom(val: Any) -> tuple[str, str | None]:
    """Normalize an explicit `Add into BOM` value or return a fail-closed error reason."""
    if isinstance(val, bool):
        return ("true" if val else "false"), None
    if isinstance(val, int):
        if val in (0, 1):
            return str(val), None
        return "yes", f"整数值仅支持 0 或 1，实际为 {val}"
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.lower() in _VALID_ADD_INTO_BOM_VALUES:
            return stripped, None
        return "yes", f"无法识别的字符串取值 {stripped!r}（合法值：yes/no/true/false/1/0/是/否）"
    return "yes", f"不支持的值类型 {type(val).__name__}"


def _format_board_candidates(targets: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Return board candidates deterministically sorted by (pcb_uuid, pcb_rel)."""
    return [
        {
            "board_id": t["board_id"],
            "board_title": t["board_title"],
            "pcb_uuid": t["pcb_uuid"],
            "pcb_title": t["pcb_title"],
            "pcb_file": t["pcb_rel"],
        }
        for t in sorted(targets, key=lambda item: (item["pcb_uuid"], item["pcb_rel"]))
    ]


def _collect_sim_schematic_info(
    profile: dict[str, Any],
    sheets_map: dict[str, Any],
    uuid_to_file: dict[str, Path],
) -> tuple[set[str], set[Path]]:
    """Collect simulation schematic UUIDs and `.esch2` files to exclude from PCB enrichment."""
    raw_sim = profile.get("simSchematics")
    sim_sch_uuids: set[str] = set()
    sim_sch_files: set[Path] = set()
    entries: list[tuple[str | None, Any]] = []
    if isinstance(raw_sim, dict):
        entries = [(str(k), v) for k, v in raw_sim.items()]
    elif isinstance(raw_sim, list):
        entries = [(None, v) for v in raw_sim]

    for key_id, item in entries:
        if key_id:
            sim_sch_uuids.add(key_id)
        if isinstance(item, str) and item.strip():
            sim_sch_uuids.add(item.strip())
        elif isinstance(item, dict):
            u = str(item.get("uuid") or "").strip()
            if u:
                sim_sch_uuids.add(u)
            item_sheets = item.get("sheets")
            if isinstance(item_sheets, dict):
                for sk, sv in item_sheets.items():
                    sim_sch_uuids.add(str(sk))
                    if isinstance(sv, dict) and sv.get("uuid"):
                        sim_sch_uuids.add(str(sv["uuid"]))
            elif isinstance(item_sheets, list):
                for sv in item_sheets:
                    if isinstance(sv, str) and sv.strip():
                        sim_sch_uuids.add(sv.strip())
                    elif isinstance(sv, dict) and sv.get("uuid"):
                        sim_sch_uuids.add(str(sv["uuid"]))

    for u in sim_sch_uuids:
        sf = uuid_to_file.get(u)
        if sf is not None:
            sim_sch_files.add(sf)
    for sh in sheets_map.values():
        if isinstance(sh, dict) and str(sh.get("schematic_uuid") or "") in sim_sch_uuids:
            sf = uuid_to_file.get(str(sh.get("uuid") or ""))
            if sf is not None:
                sim_sch_files.add(sf)
    return sim_sch_uuids, sim_sch_files


def _classify_component_role(
    designator: str,
    device_name: str,
    footprint_name: str,
    supplier_fp: str,
    lcsc: str | None,
    add_into_bom: str,
    value: str,
    fp_geom: dict[str, Any],
) -> tuple[str, str]:
    """Classify a component into NON_BOM, DNP, THT, or SMD with an audit reason."""
    combined = f"{designator} {device_name} {footprint_name} {supplier_fp}".upper()
    if fp_geom["pad_count"] == 0 and (any(k in combined for k in NON_BOM_KEYWORDS) or not lcsc):
        return "NON_BOM", "0 焊盘非电气图元（如二维码/标识/机械框）"
    if any(k in combined for k in ("QRCODE", "QR_CODE", "二维码", "FIDUCIAL")):
        return "NON_BOM", "非 BOM 工艺标识/二维码图元"

    bom_flag = add_into_bom.strip().lower()
    if bom_flag in {"no", "false", "0", "否"}:
        return "DNP", f"Add into BOM={add_into_bom}"
    val_upper = value.strip().upper()
    if val_upper in {"DNP", "NC", "NM", "DO NOT POPULATE", "不贴", "不装"} or "DNP" in val_upper.split():
        return "DNP", f"器件值标记为不贴装 ({value})"

    # THT vs SMD determination.
    tht_pads = fp_geom["tht_pad_count"]
    smd_pads = fp_geom["smd_pad_count"]
    fp_text = f"{footprint_name} {supplier_fp}".upper()

    if smd_pads == 0 and tht_pads > 0:
        return "THT", f"全部 {tht_pads} 个焊盘为通孔插装焊盘"
    if any(h in fp_text for h in THT_PACKAGE_HINTS) and smd_pads == 0:
        return "THT", f"封装标识为插件 ({supplier_fp or footprint_name})"
    if smd_pads > 0 and tht_pads > 0:
        # Hybrid SMT connector (e.g. Type-C with SMD signal pads + THT shield/locator pegs).
        if smd_pads >= 4 or "SMD" in fp_text or "SMT" in fp_text:
            return "SMD", f"混合贴片器件（{smd_pads} SMD 焊盘 + {tht_pads} 通孔定位/屏蔽脚）"
        return "THT", f"主电气脚为插件（{tht_pads} 通孔焊盘 / {smd_pads} 贴片焊盘）"
    return "SMD", f"贴片器件（{smd_pads} SMD 焊盘）" if smd_pads else "默认贴片器件"


def _extract_lcsc(attrs: dict[str, Any], dev_attrs: dict[str, Any]) -> str | None:
    """Extract normalized LCSC part number (e.g. C1525) from component/device attributes."""
    for src in (attrs, dev_attrs):
        for key in ("Supplier Part", "LCSC Part", "LCSC", "LCSC Part Number", "立创商城编号"):
            raw = src.get(key)
            if isinstance(raw, str):
                m = re.search(r"\b(C\d{3,})\b", raw.strip().upper())
                if m:
                    return m.group(1)
    return None


def _extract_symbol_pins(symbol_segments: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Map symbol_uuid -> {pin_number: pin_name}."""
    result: dict[str, dict[str, str]] = {}
    for sym_uuid, seg in symbol_segments.items():
        active = resolve_v4_records(seg["records"])
        pin_attrs: dict[str, dict[str, str]] = {}
        for rec in active:
            if rec["type"] == "ATTR" and isinstance(rec["data"], dict):
                pid = rec["data"].get("parentId")
                k = rec["data"].get("key")
                v = rec["data"].get("value")
                if pid and k in ("Pin Name", "Pin Number") and v is not None:
                    pin_attrs.setdefault(str(pid), {})[str(k)] = str(v)
        num_to_name: dict[str, str] = {}
        for attrs in pin_attrs.values():
            pnum = attrs.get("Pin Number")
            pname = attrs.get("Pin Name")
            if pnum:
                num_to_name[str(pnum).strip()] = str(pname or pnum).strip()
        result[sym_uuid] = num_to_name
    return result


def _parse_schematic_enrichment(
    sch_files: list[Path], project_root: Path
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Parse linked .esch2 files to extract component attributes, symbol pin names, and passive comments."""
    by_designator: dict[str, dict[str, Any]] = {}
    parse_errors: list[dict[str, Any]] = []
    untrusted_comments: list[str] = []

    for sf in sch_files:
        rel = sf.relative_to(project_root).as_posix()
        segs, errs = parse_document_file(sf, rel)
        parse_errors.extend(errs)
        sym_segs = {s["uuid"]: s for s in segs if s["docType"] == "SYMBOL"}
        sym_pins = _extract_symbol_pins(sym_segs)
        dev_metas: dict[str, dict[str, Any]] = {}
        for s in segs:
            if s["docType"] == "DEVICE":
                for rec in resolve_v4_records(s["records"]):
                    if rec["type"] == "META" and isinstance(rec["data"], dict):
                        dev_metas[s["uuid"]] = rec["data"]

        for s in segs:
            if s["docType"] != "SCH_PAGE":
                continue
            active = resolve_v4_records(s["records"])
            attrs_by_parent: dict[str, dict[str, Any]] = {}
            attr_lines_by_parent: dict[str, dict[str, int]] = {}
            for rec in active:
                tp = rec["type"]
                d = rec["data"]
                if not isinstance(d, dict):
                    continue
                if tp == "ATTR":
                    pid = str(d.get("parentId") or "")
                    if pid and d.get("key") is not None:
                        key_str = str(d["key"])
                        attrs_by_parent.setdefault(pid, {})[key_str] = d.get("value")
                        attr_lines_by_parent.setdefault(pid, {})[key_str] = rec["line_no"]
                elif tp in ("TEXT", "STRING"):
                    txt = str(d.get("text") or d.get("value") or "").strip()
                    if txt:
                        untrusted_comments.append(txt)

            for rec in active:
                if rec["type"] != "COMPONENT":
                    continue
                cid = rec["id"]
                cattrs = attrs_by_parent.get(cid, {})
                calines = attr_lines_by_parent.get(cid, {})
                des = str(cattrs.get("Designator") or "").strip()
                if not des or des.endswith("?"):
                    continue
                sym_uuid = str(cattrs.get("Symbol") or "")
                dev_uuid = str(cattrs.get("Device") or "")
                dev_meta = dev_metas.get(dev_uuid, {})
                dev_attrs = dev_meta.get("attributes", {}) if isinstance(dev_meta.get("attributes"), dict) else {}
                entry = by_designator.setdefault(des, {})
                if sym_uuid and sym_uuid in sym_pins:
                    entry["pin_names"] = sym_pins[sym_uuid]
                if cattrs.get("Value") and not entry.get("value"):
                    entry["value"] = str(cattrs["Value"])
                raw_sch_bom = cattrs.get("Add into BOM")
                if _is_attr_present(raw_sch_bom):
                    entry["add_into_bom"] = raw_sch_bom
                    entry["add_into_bom_file"] = rel
                    entry["add_into_bom_line_no"] = calines.get("Add into BOM", rec["line_no"])
                lcsc = _extract_lcsc(cattrs, dev_attrs)
                if lcsc and not entry.get("lcsc"):
                    entry["lcsc"] = lcsc
                if dev_meta.get("title") and not entry.get("device_name"):
                    entry["device_name"] = str(dev_meta["title"])
                if dev_attrs.get("LCSC Part Name") and not entry.get("description"):
                    entry["description"] = str(dev_attrs["LCSC Part Name"])

    return by_designator, parse_errors, untrusted_comments


def _parse_optional_layer_id(raw: Any) -> int | None:
    if isinstance(raw, list) and len(raw) >= 2:
        raw = raw[1]
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _build_copper_stack_order(declared_copper: dict[int, dict[str, Any]]) -> list[int]:
    """Return physical copper stack order: Top (1), sorted Inner (15..46), Bottom (2)."""
    if not declared_copper:
        return [1, 2]
    lids = set(declared_copper.keys())
    inners = sorted(lid for lid in lids if lid not in (1, 2))
    stack: list[int] = []
    if 1 in lids:
        stack.append(1)
    stack.extend(inners)
    if 2 in lids:
        stack.append(2)
    return stack or [1, 2]


def _resolve_via_span(d: dict[str, Any], copper_stack: list[int]) -> dict[str, Any]:
    """Extract via plating, layer span, and unused inner layers conservatively."""
    via_type = str(d.get("viaType") or "").strip().upper()
    raw_plated = d.get("plated")
    plated_known = raw_plated is None or isinstance(raw_plated, bool)
    if isinstance(raw_plated, bool):
        plated = raw_plated
    elif raw_plated is None:
        plated = via_type not in ("NPTH", "NON_PLATED", "NONPLATED")
    else:
        plated = False

    raw_unused = d.get("unusedInnerLayers")
    unused_inner: list[int] = []
    unused_ok = True
    if raw_unused is None:
        unused_inner = []
    elif isinstance(raw_unused, list):
        for entry in raw_unused:
            lid = _parse_optional_layer_id(entry)
            if lid is None:
                unused_ok = False
                break
            unused_inner.append(lid)
    else:
        unused_ok = False
    unused_set = set(unused_inner)

    from_raw = next((d.get(k) for k in ("fromLayer", "startLayer", "startLayerId", "layerFrom", "topLayer") if d.get(k) is not None), None)
    to_raw = next((d.get(k) for k in ("toLayer", "endLayer", "endLayerId", "layerTo", "bottomLayer") if d.get(k) is not None), None)
    from_layer = _parse_optional_layer_id(from_raw)
    to_layer = _parse_optional_layer_id(to_raw)

    span_known = True
    connected: list[int] = []
    if not plated_known or not unused_ok:
        span_known = False
    elif not plated:
        connected = []
    elif from_raw is not None or to_raw is not None:
        if from_layer is None or to_layer is None or from_layer not in copper_stack or to_layer not in copper_stack:
            span_known = False
        else:
            i1, i2 = copper_stack.index(from_layer), copper_stack.index(to_layer)
            lo, hi = (i1, i2) if i1 <= i2 else (i2, i1)
            connected = [lid for lid in copper_stack[lo : hi + 1] if lid not in unused_set or lid in (from_layer, to_layer)]
    elif via_type in THROUGH_VIA_TYPES:
        connected = [lid for lid in copper_stack if lid not in unused_set]
    else:
        # Blind/buried/unknown via type without explicit valid layer endpoints.
        span_known = False

    return {
        "via_type": via_type or "NORMAL",
        "plated": plated,
        "from_layer": from_layer,
        "to_layer": to_layer,
        "unused_inner_layers": sorted(unused_set),
        "connected_layers": connected,
        "layer_span_known": span_known,
    }


def _resolve_footprint_info(
    fp_uuid: str,
    dev_uuid: str,
    footprint_data: dict[str, dict[str, Any]],
    device_metas: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Resolve component footprint graphics following EasyEDA Pro lib resolution order.

    Mirrors `easyeda-viewer/src/core/render/pcb.ts` L1200-1204:
    1. Component `Footprint` attr pointing to an embedded `FOOTPRINT` segment.
    2. Component `Footprint` attr pointing to a `DEVICE` meta segment whose
       `attributes.Footprint` names the real `FOOTPRINT` segment.
    3. Fallback to component `Device` meta segment's `attributes.Footprint`
       (handles placed components such as `H1`/`H4`/`LED1`/`LED2` in RA6E2 whose
       instance `Footprint` attribute is empty).
    """
    candidates: list[str] = []
    if fp_uuid:
        candidates.append(fp_uuid)
        fp_dev_meta = device_metas.get(fp_uuid)
        if isinstance(fp_dev_meta, dict):
            fp_dev_attrs = fp_dev_meta.get("attributes") if isinstance(fp_dev_meta.get("attributes"), dict) else {}
            nested_fp = str(fp_dev_attrs.get("Footprint") or "").strip()
            if nested_fp:
                candidates.append(nested_fp)
    if dev_uuid and dev_uuid != fp_uuid:
        dev_meta = device_metas.get(dev_uuid)
        if isinstance(dev_meta, dict):
            dev_attrs = dev_meta.get("attributes") if isinstance(dev_meta.get("attributes"), dict) else {}
            dev_fp = str(dev_attrs.get("Footprint") or "").strip()
            if dev_fp:
                candidates.append(dev_fp)
    for cand in candidates:
        info = footprint_data.get(cand)
        if info is not None:
            return info
    return {"title": "", "meta": {}, "pads": [], "origin_x": 0.0, "origin_y": 0.0}


def _find_project_root_and_index(path: Path) -> tuple[Path, Path]:
    """Locate the project root folder and its .eprj3 index JSON file."""
    safe_name = sanitize_untrusted_text(path.name or ".", max_len=120)
    if not path.exists():
        raise FileNotFoundError(f"工程路径不存在：{safe_name}")
    if path.is_file():
        if path.suffix.lower() != ".eprj3":
            raise ValueError(f"不支持的文件类型：{safe_name}（请传入 .eprj3 工程目录或 .eprj3 索引文件）")
        return path.parent, path
    index_files = sorted(path.glob("*.eprj3"))
    if not index_files:
        raise FileNotFoundError(f"目录 {safe_name} 中未找到 .eprj3 工程索引文件")
    return path, index_files[0]


def inspect_eprj3(
    project_path: str | Path,
    board_id: str | None = None,
    *,
    include_project_root: bool = False,
) -> dict[str, Any]:
    """Read-only inspection of an EasyEDA Pro .eprj3 folder project.

    Returns a structured dictionary with:
    - status: 'ok' | 'needs_board_selection' | 'warning' | 'error'
    - board dimensions (mm), copper layers & empty layer flags, thickness (mm), mounting sides
    - component list split into SMD / THT / DNP / NON_BOM
    - fine-pitch / BGA / 0201 / drill density / min trace width features
    - basic netlist & pin-to-net connections
    - parse_errors (with exact file & line_no) and warnings
    """
    path = Path(project_path)
    try:
        root, index_path = _find_project_root_and_index(path)
    except (FileNotFoundError, ValueError) as exc:
        return {
            "status": "error",
            "error": str(exc),
            "parse_errors": [],
            "warnings": [],
        }

    try:
        idx = json.loads(decode_text_safe(index_path.read_bytes()))
    except json.JSONDecodeError as exc:
        return {
            "status": "error",
            "error": f"工程索引文件 {index_path.name} JSON 损坏：第 {exc.lineno} 行第 {exc.colno} 列 ({exc.msg})",
            "parse_errors": [
                {
                    "file": index_path.name,
                    "line_no": exc.lineno,
                    "reason": f"索引 JSON 语法损坏：{exc.msg}",
                    "snippet": "",
                }
            ],
            "warnings": [],
        }

    if not isinstance(idx, dict):
        return {"status": "error", "error": "索引文件顶层不是 JSON 对象", "parse_errors": [], "warnings": []}

    project_name = str(idx.get("name") or index_path.stem)
    profile = idx.get("profile") if isinstance(idx.get("profile"), dict) else {}
    raw_proj_uuid = idx.get("uuid") if isinstance(idx.get("uuid"), str) and idx.get("uuid").strip() else profile.get("uuid")
    project_uuid = raw_proj_uuid.strip() if isinstance(raw_proj_uuid, str) and raw_proj_uuid.strip() else None

    # Scan all source files under root.
    doc_files = sorted(
        p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in {".epcb2", ".esch2", ".epan2"}
    )
    if not doc_files:
        return {
            "status": "error",
            "project_uuid": project_uuid,
            "project_name": project_name,
            "error": ".eprj3 仅是工程索引，请提供包含 pcb/ 与 sch/ 源码文件的完整工程文件夹",
            "parse_errors": [],
            "warnings": [],
        }

    # Build uuid -> file mapping by scanning DOCHEAD lines.
    uuid_to_file: dict[str, Path] = {}
    for df in doc_files:
        text = decode_text_safe(df.read_bytes())
        for raw_line in text.splitlines():
            t = raw_line.strip()
            if not t.startswith('{"type":"DOCHEAD"') and '"DOCHEAD"' not in t[:40]:
                continue
            sep = t.find("||")
            if sep <= 0:
                continue
            tail = t[sep + 2 :]
            if tail.endswith("|"):
                tail = tail[:-1]
            try:
                inner = json.loads(tail)
                if isinstance(inner, dict) and inner.get("uuid"):
                    uuid_to_file[str(inner["uuid"])] = df
            except json.JSONDecodeError:
                continue

    boards_map = profile.get("boards") if isinstance(profile.get("boards"), dict) else {}
    pcbs_map = profile.get("pcbs") if isinstance(profile.get("pcbs"), dict) else {}
    schs_map = profile.get("schematics") if isinstance(profile.get("schematics"), dict) else {}
    sheets_map = profile.get("sheets") if isinstance(profile.get("sheets"), dict) else {}
    panels_map = profile.get("panels") if isinstance(profile.get("panels"), dict) else {}

    # Build available PCB targets.
    pcb_targets: list[dict[str, Any]] = []
    for p_info in pcbs_map.values():
        if not isinstance(p_info, dict):
            continue
        p_uuid = str(p_info.get("uuid") or "")
        b_uuid = str(p_info.get("board") or "")
        b_info = boards_map.get(b_uuid, {}) if isinstance(boards_map.get(b_uuid), dict) else {}
        p_file = uuid_to_file.get(p_uuid)
        if p_file is None:
            # Fallback by title filename match.
            title = str(p_info.get("title") or "")
            cand = root / "pcb" / f"{title}.epcb2"
            if cand.exists():
                p_file = cand
        if p_file is not None:
            pcb_targets.append(
                {
                    "board_ref": b_uuid,
                    "board_id": b_uuid or p_uuid,
                    "board_title": str(b_info.get("title") or p_info.get("title") or p_uuid),
                    "pcb_uuid": p_uuid,
                    "pcb_title": str(p_info.get("title") or p_file.stem),
                    "pcb_file": p_file,
                    "pcb_rel": p_file.relative_to(root).as_posix(),
                }
            )

    # Fallback if profile.pcbs was empty: discover .epcb2 files directly.
    if not pcb_targets:
        for pf in sorted(p for p in doc_files if p.suffix.lower() == ".epcb2"):
            pcb_targets.append(
                {
                    "board_ref": "",
                    "board_id": pf.stem,
                    "board_title": pf.stem,
                    "pcb_uuid": pf.stem,
                    "pcb_title": pf.stem,
                    "pcb_file": pf,
                    "pcb_rel": pf.relative_to(root).as_posix(),
                }
            )

    if not pcb_targets:
        return {
            "status": "error",
            "project_uuid": project_uuid,
            "project_name": project_name,
            "error": "工程中未找到任何 .epcb2 PCB 源码文件",
            "parse_errors": [],
            "warnings": [],
        }

    # Multi-board selection check (order-independent, deterministic 3-tier unique match).
    selected: dict[str, Any] | None = None
    if len(pcb_targets) > 1 and not board_id:
        out: dict[str, Any] = {
            "status": "needs_board_selection",
            "project_uuid": project_uuid,
            "project_name": project_name,
            "message": f"检测到多板工程（共 {len(pcb_targets)} 个 PCB），请通过 --board / board_id 指定目标板卡",
            "available_boards": _format_board_candidates(pcb_targets),
            "parse_errors": [],
            "warnings": [],
        }
        if include_project_root:
            out["project_root"] = str(root)
        return out

    if board_id:
        needle = board_id.strip()
        uuid_matches = [t for t in pcb_targets if t["pcb_uuid"] == needle]
        ambiguous_matches: list[dict[str, Any]] | None = None
        if len(uuid_matches) == 1:
            selected = uuid_matches[0]
        elif len(uuid_matches) > 1:
            ambiguous_matches = uuid_matches
        else:
            pcb_matches = [
                t for t in pcb_targets if needle in {t["pcb_title"], t["pcb_file"].stem, t["pcb_rel"]}
            ]
            if len(pcb_matches) == 1:
                selected = pcb_matches[0]
            elif len(pcb_matches) > 1:
                ambiguous_matches = pcb_matches
            else:
                board_matches = [t for t in pcb_targets if needle in {t["board_id"], t["board_title"]}]
                if len(board_matches) == 1:
                    selected = board_matches[0]
                elif len(board_matches) > 1:
                    ambiguous_matches = board_matches

        if ambiguous_matches is not None:
            sorted_matches = _format_board_candidates(ambiguous_matches)
            out = {
                "status": "needs_board_selection",
                "project_uuid": project_uuid,
                "project_name": project_name,
                "ambiguous_board_id": needle,
                "message": (
                    f"板卡标识 '{sanitize_untrusted_text(needle, max_len=64)}' 存在歧义，"
                    f"同时命中 {len(sorted_matches)} 个 PCB；请改用唯一的 pcb_uuid 或唯一 pcb_title 指定目标板卡"
                ),
                "available_boards": sorted_matches,
                "parse_errors": [],
                "warnings": [],
            }
            if include_project_root:
                out["project_root"] = str(root)
            return out
        if selected is None:
            sorted_boards = _format_board_candidates(pcb_targets)
            return {
                "status": "error",
                "project_uuid": project_uuid,
                "project_name": project_name,
                "error": f"未找到指定的板卡 '{board_id}'，可选板卡：{[b['pcb_title'] for b in sorted_boards]}",
                "available_boards": sorted_boards,
                "parse_errors": [],
                "warnings": [],
            }
    else:
        selected = pcb_targets[0]

    # Parse selected PCB file.
    pcb_segs, parse_errors = parse_document_file(selected["pcb_file"], selected["pcb_rel"])
    warnings: list[str] = []

    pcb_seg = next((s for s in reversed(pcb_segs) if s["docType"] == "PCB"), None)
    if pcb_seg is None:
        return {
            "status": "error",
            "project_uuid": project_uuid,
            "project_name": project_name,
            "error": f"文件 {selected['pcb_rel']} 中未找到有效 PCB 文档段",
            "parse_errors": parse_errors,
            "warnings": warnings,
        }

    # Build embedded DEVICE, FOOTPRINT, SYMBOL maps from PCB file.
    device_metas: dict[str, dict[str, Any]] = {}
    device_meta_lines: dict[str, int] = {}
    footprint_data: dict[str, dict[str, Any]] = {}
    symbol_segs: dict[str, dict[str, Any]] = {}
    for seg in pcb_segs:
        dt = seg["docType"]
        if dt == "DEVICE":
            for r in resolve_v4_records(seg["records"]):
                if r["type"] == "META" and isinstance(r["data"], dict):
                    device_metas[seg["uuid"]] = r["data"]
                    device_meta_lines[seg["uuid"]] = r["line_no"]
        elif dt == "FOOTPRINT":
            fp_active = resolve_v4_records(seg["records"])
            fp_meta = next((r["data"] for r in fp_active if r["type"] == "META" and isinstance(r["data"], dict)), {})
            fp_canvas = next((r["data"] for r in fp_active if r["type"] == "CANVAS" and isinstance(r["data"], dict)), {})
            raw_ox = fp_canvas.get("originX")
            raw_oy = fp_canvas.get("originY")
            fp_pads = [r["data"] for r in fp_active if r["type"] == "PAD" and isinstance(r["data"], dict)]
            footprint_data[seg["uuid"]] = {
                "title": str(fp_meta.get("title") or ""),
                "meta": fp_meta,
                "pads": fp_pads,
                "origin_x": float(raw_ox) if _is_finite_num(raw_ox) else 0.0,
                "origin_y": float(raw_oy) if _is_finite_num(raw_oy) else 0.0,
            }
        elif dt == "SYMBOL":
            symbol_segs[seg["uuid"]] = seg

    pcb_symbol_pins = _extract_symbol_pins(symbol_segs)

    # Find linked schematic sheets for this board with strict multi-board isolation.
    is_multiboard = (len(pcb_targets) > 1) or (len(boards_map) > 1)
    sim_sch_uuids, sim_sch_files = _collect_sim_schematic_info(profile, sheets_map, uuid_to_file)
    all_esch2 = sorted(
        (p for p in doc_files if p.suffix.lower() == ".esch2"),
        key=lambda p: p.relative_to(root).as_posix(),
    )
    linked_sch_files: list[Path] = []
    target_board_ref = str(selected.get("board_ref") or "").strip()

    if is_multiboard:
        if target_board_ref:
            linked_sch_uuids = {
                str(s.get("uuid"))
                for s in schs_map.values()
                if isinstance(s, dict)
                and str(s.get("uuid") or "") not in sim_sch_uuids
                and str(s.get("board") or "").strip() == target_board_ref
            }
            for sh in sheets_map.values():
                if isinstance(sh, dict) and str(sh.get("schematic_uuid") or "") in linked_sch_uuids:
                    sf = uuid_to_file.get(str(sh.get("uuid") or ""))
                    if sf and sf not in sim_sch_files and sf not in linked_sch_files:
                        linked_sch_files.append(sf)
            linked_sch_files.sort(key=lambda p: p.relative_to(root).as_posix())
        if not linked_sch_files and all_esch2:
            warnings.append(
                "多板工程中当前选中板卡未关联专属原理图，已跳过其他板卡的原理图属性补全，避免跨板影响 BOM/DNP"
            )
    else:
        linked_sch_uuids = {
            str(s.get("uuid"))
            for s in schs_map.values()
            if isinstance(s, dict)
            and str(s.get("uuid") or "") not in sim_sch_uuids
            and (not target_board_ref or str(s.get("board") or "").strip() == target_board_ref or len(boards_map) <= 1)
        }
        for sh in sheets_map.values():
            if isinstance(sh, dict) and str(sh.get("schematic_uuid") or "") in linked_sch_uuids:
                sf = uuid_to_file.get(str(sh.get("uuid") or ""))
                if sf and sf not in sim_sch_files and sf not in linked_sch_files:
                    linked_sch_files.append(sf)
        linked_sch_files.sort(key=lambda p: p.relative_to(root).as_posix())
        if not linked_sch_files:
            non_sim_esch2 = [p for p in all_esch2 if p not in sim_sch_files]
            if non_sim_esch2:
                linked_sch_files = non_sim_esch2
            elif not sheets_map:
                linked_sch_files = all_esch2

    sch_enrichment, sch_errors, untrusted_comments = _parse_schematic_enrichment(linked_sch_files, root)
    parse_errors.extend(sch_errors)

    # Resolve V4 active records in the PCB segment.
    active_recs = resolve_v4_records(pcb_seg["records"])

    # 1. CANVAS unit validation (strict lowercase check) with explicit default-mil disclosure.
    canvas_rec = next((r["data"] for r in active_recs if r["type"] == "CANVAS" and isinstance(r["data"], dict)), None)
    canvas_unit: str | None = None
    canvas_unit_valid = True
    canvas_unit_defaulted = False
    canvas_unit_source = "explicit"
    if canvas_rec is None:
        warnings.append("PCB 缺少 CANVAS 记录，已按默认 mil 内部坐标解析（请核实实物尺寸）")
        canvas_unit = None
        canvas_unit_defaulted = True
        canvas_unit_source = "missing_canvas_default_mil"
    else:
        raw_unit = canvas_rec.get("unit")
        if raw_unit is None or (isinstance(raw_unit, str) and not raw_unit.strip()):
            canvas_unit = "mil"
            canvas_unit_defaulted = True
            canvas_unit_source = "missing_unit_default_mil"
            warnings.append("CANVAS 缺少 unit 字段，已按默认 mil 内部坐标解析（请核实实物尺寸）")
        else:
            canvas_unit = str(raw_unit)
            if canvas_unit not in VALID_CANVAS_UNITS:
                canvas_unit_valid = False
                canvas_unit_source = "invalid_unit"
                warnings.append(
                    f"CANVAS.unit 值 '{sanitize_untrusted_text(canvas_unit, max_len=32)}' 不符合小写规范（合法值：mil / mm / inch），已标记待确认"
                )

    # 2. Board outline dimensions, exact primitives, adaptive segments & unverified ledger (Layer 11).
    outline_extracted = _extract_layer11_outline(active_recs, warnings=warnings)
    raw_width_mm = outline_extracted["raw_width_mm"]
    raw_height_mm = outline_extracted["raw_height_mm"]
    outline_source = outline_extracted["outline_source"]
    width_mm = round(raw_width_mm, 3) if raw_width_mm is not None else None
    height_mm = round(raw_height_mm, 3) if raw_height_mm is not None else None
    outline_segments = outline_extracted["outline_segments"]
    outline_primitives = outline_extracted["outline_primitives"]
    unverified_outline_primitives = outline_extracted["unverified_outline_primitives"]
    if raw_width_mm is None or raw_height_mm is None:
        warnings.append("未能从 Board Outline Layer (Layer 11) 提取闭合板框尺寸")

    # 3. Copper layers & empty inner layer detection.
    declared_copper: dict[int, dict[str, Any]] = {}
    for rec in active_recs:
        if rec["type"] != "LAYER" or not isinstance(rec["data"], dict):
            continue
        d = rec["data"]
        lid = _extract_layer_id(rec["id_val"], d)
        ltype = str(d.get("layerType") or "").upper()
        lname = str(d.get("layerName") or f"Layer {lid}")
        in_use = bool(d.get("use")) if "use" in d else bool(int(d.get("status", 0)) & 1)
        if lid is None:
            continue
        is_copper = ltype in COPPER_LAYER_TYPES or lid in (1, 2) or (15 <= lid <= 46)
        if is_copper and in_use:
            declared_copper[lid] = {"layer_id": lid, "layer_type": ltype, "layer_name": lname, "primitive_count": 0}

    # Pre-index active POURED records by parent POUR id (orphan POURED records are stale caches).
    poured_by_parent: dict[str, dict[str, Any]] = {}
    for rec in active_recs:
        if rec["type"] != "POURED" or not isinstance(rec["data"], dict):
            continue
        id_val = rec["id_val"]
        parent_id = ""
        if isinstance(id_val, list) and len(id_val) >= 2 and str(id_val[0]) == "POURED":
            parent_id = str(id_val[1]).strip()
        elif isinstance(rec["id"], str) and rec["id"].startswith("POURED,"):
            parent_id = rec["id"].split(",", 1)[1].strip()
        if parent_id:
            poured_by_parent[parent_id] = rec["data"]

    copper_stack = _build_copper_stack_order(declared_copper)

    # Count copper activity & collect trace width / via drills / DFM geometry.
    min_trace_width_mil: float | None = None
    via_count = 0
    panelize_on = False
    via_geometries: list[dict[str, Any]] = []
    tracks_by_net: dict[str, list[dict[str, Any]]] = {}
    pours_by_net: dict[str, list[dict[str, Any]]] = {}
    unverified_arcs: list[dict[str, Any]] = []
    unverified_tracks: list[dict[str, Any]] = []

    for rec in active_recs:
        tp = rec["type"]
        d = rec["data"]
        if not isinstance(d, dict):
            continue
        if tp == "PANELIZE":
            panelize_on = bool(d.get("on"))
            continue
        if tp == "VIA":
            via_count += 1
            vx = d.get("centerX")
            vy = d.get("centerY")
            if _is_finite_num(vx) and _is_finite_num(vy):
                hole_d_mil = float(d.get("holeDiameter") or 0.0) if _is_finite_num(d.get("holeDiameter")) else 0.0
                outer_d_mil = float(d.get("viaDiameter") or hole_d_mil or 0.0) if _is_finite_num(d.get("viaDiameter")) else hole_d_mil
                via_span = _resolve_via_span(d, copper_stack)
                via_geometries.append(
                    {
                        "id": rec["id"],
                        "net": str(d.get("netName") or "").strip(),
                        "cx_mm": round(float(vx) * MIL_TO_MM, 5),
                        "cy_mm": round(float(vy) * MIL_TO_MM, 5),
                        "hole_diameter_mm": round(hole_d_mil * MIL_TO_MM, 5),
                        "outer_diameter_mm": round(outer_d_mil * MIL_TO_MM, 5),
                        **via_span,
                    }
                )
            continue
        if tp in ("STRING", "TEXT"):
            txt = str(d.get("text") or d.get("value") or "").strip()
            if txt and len(txt) >= 12:
                untrusted_comments.append(txt)
        lid = _extract_layer_id(rec["id_val"], d)
        if lid in declared_copper and tp in ("LINE", "ARC", "CARC", "POLY", "POUR", "FILL", "PAD", "COMPONENT"):
            declared_copper[lid]["primitive_count"] += 1
        if lid in declared_copper and tp in ("LINE", "ARC", "CARC"):
            net_name = str(d.get("netName") or "").strip()
            ltype = declared_copper[lid]["layer_type"]
            track_id = str(rec["id"])
            sx_mil = _parse_strict_finite_num(d.get("startX"))
            sy_mil = _parse_strict_finite_num(d.get("startY"))
            ex_mil = _parse_strict_finite_num(d.get("endX"))
            ey_mil = _parse_strict_finite_num(d.get("endY"))
            endpoints_ok = all(v is not None for v in (sx_mil, sy_mil, ex_mil, ey_mil))
            w_mil = _parse_strict_finite_num(d.get("width")) if "width" in d else None
            width_ok = w_mil is not None and w_mil > 0.0
            if tp == "LINE":
                if not endpoints_ok:
                    unverified_tracks.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "kind": "line",
                            "reason": "invalid_or_missing_track_endpoints",
                        }
                    )
                    continue
                if not width_ok or w_mil is None:
                    unverified_tracks.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "kind": "line",
                            "reason": "invalid_or_missing_track_width",
                        }
                    )
                    continue
                if min_trace_width_mil is None or w_mil < min_trace_width_mil:
                    min_trace_width_mil = w_mil
                assert sx_mil is not None and sy_mil is not None and ex_mil is not None and ey_mil is not None
                bucket = tracks_by_net.setdefault(net_name, [])
                bucket.append(
                    {
                        "id": track_id,
                        "parent_id": track_id,
                        "layer_id": lid,
                        "layer_type": ltype,
                        "x1_mm": round(sx_mil * MIL_TO_MM, 5),
                        "y1_mm": round(sy_mil * MIL_TO_MM, 5),
                        "x2_mm": round(ex_mil * MIL_TO_MM, 5),
                        "y2_mm": round(ey_mil * MIL_TO_MM, 5),
                        "width_mil": round(w_mil, 4),
                        "width_mm": round(w_mil * MIL_TO_MM, 5),
                        "kind": "line",
                    }
                )
            else:
                if not endpoints_ok:
                    unverified_arcs.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "reason": "invalid_or_missing_arc_endpoints",
                            "angle_deg": None,
                            "chord_error_mm": None,
                        }
                    )
                    continue
                ang = _parse_strict_finite_num(d.get("angle")) if "angle" in d else None
                if not width_ok or w_mil is None:
                    unverified_arcs.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "reason": "invalid_or_missing_arc_width",
                            "angle_deg": ang,
                            "chord_error_mm": None,
                        }
                    )
                    continue
                if ang is None:
                    unverified_arcs.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "reason": "invalid_or_missing_arc_angle",
                            "angle_deg": None,
                            "chord_error_mm": None,
                        }
                    )
                    continue
                if abs(ang) < 1e-6:
                    unverified_arcs.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "reason": "degenerate_zero_angle_arc",
                            "angle_deg": ang,
                            "chord_error_mm": None,
                        }
                    )
                    continue
                if min_trace_width_mil is None or w_mil < min_trace_width_mil:
                    min_trace_width_mil = w_mil
                assert sx_mil is not None and sy_mil is not None and ex_mil is not None and ey_mil is not None
                arc_tail, chord_err_mm, arc_err_reason, arc_geom = _sample_arc_adaptive_mil_info(
                    sx_mil,
                    sy_mil,
                    ex_mil,
                    ey_mil,
                    ang,
                    max_sag_mm=POUR_ARC_MAX_SAG_MM,
                    max_segs=TRACK_ARC_MAX_SEGMENTS,
                    allow_over_sag=True,
                )
                if arc_tail is None or arc_geom is None:
                    unverified_arcs.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "reason": arc_err_reason or "invalid_arc_track",
                            "angle_deg": ang,
                            "chord_error_mm": None,
                        }
                    )
                    continue
                arc_pts = [(sx_mil, sy_mil), *arc_tail]
                n_segs = len(arc_pts) - 1
                is_over_sag = arc_err_reason == "arc_chord_error_exceeds_limit"
                if is_over_sag:
                    unverified_arcs.append(
                        {
                            "id": track_id,
                            "parent_id": track_id,
                            "layer_id": lid,
                            "net": net_name,
                            "reason": "arc_chord_error_exceeds_limit",
                            "angle_deg": ang,
                            "chord_error_mm": round(math.ceil(chord_err_mm * 1e6) / 1e6, 6),
                        }
                    )
                # Upper-bound rounding guard when coordinates are rounded to 5 decimals (0.00001 mm).
                eff_chord_err_mm = (
                    round(math.ceil((chord_err_mm + 1.5e-5) * 1e6) / 1e6, 6)
                    if chord_err_mm > 0.0
                    else 0.0
                )
                cx_m, cy_m, r_m, a0_r, sw_r = arc_geom
                seg_sw = sw_r / n_segs
                bucket = tracks_by_net.setdefault(net_name, [])
                for seg_idx in range(n_segs):
                    x1, y1 = arc_pts[seg_idx]
                    x2, y2 = arc_pts[seg_idx + 1]
                    seg_a0 = a0_r + seg_sw * seg_idx
                    seg_rec: dict[str, Any] = {
                        "id": track_id if n_segs == 1 else f"{track_id}#{seg_idx}",
                        "parent_id": track_id,
                        "layer_id": lid,
                        "layer_type": ltype,
                        "x1_mm": round(x1 * MIL_TO_MM, 5),
                        "y1_mm": round(y1 * MIL_TO_MM, 5),
                        "x2_mm": round(x2 * MIL_TO_MM, 5),
                        "y2_mm": round(y2 * MIL_TO_MM, 5),
                        "width_mil": round(w_mil, 4),
                        "width_mm": round(w_mil * MIL_TO_MM, 5),
                        "kind": "arc",
                        "chord_error_mm": eff_chord_err_mm,
                        "arc_unverified": is_over_sag,
                        "arc_spec": [
                            round(cx_m * MIL_TO_MM, 6),
                            round(cy_m * MIL_TO_MM, 6),
                            round(r_m * MIL_TO_MM, 6),
                            round(seg_a0, 9),
                            round(seg_sw, 9),
                        ],
                    }
                    bucket.append(seg_rec)
        elif lid in declared_copper and tp == "POUR":
            net_name = str(d.get("netName") or "").strip()
            if not net_name:
                continue
            pour_id = str(rec["id"])
            poured_data = poured_by_parent.get(pour_id)
            if poured_data is not None:
                # Never treat the design boundary POUR.path as copper when a POURED record exists.
                pour_rec = _extract_poured_fill_geometry_mm(lid, pour_id, d, poured_data)
            else:
                pour_rec = _extract_pour_geometry_mm(lid, d, pour_id=pour_id)
            if pour_rec is not None:
                pours_by_net.setdefault(net_name, []).append(pour_rec)

    effective_copper = [info for info in declared_copper.values() if info["primitive_count"] > 0]
    empty_copper = [info for info in declared_copper.values() if info["primitive_count"] == 0]
    if empty_copper:
        names = [sanitize_untrusted_text(e["layer_name"], max_len=48) for e in empty_copper]
        warnings.append(f"检测到空铜层（声明启用但无任何铜皮/走线/焊盘）：{', '.join(names)}")

    # 4. Thickness calibration.
    thickness_mm, thickness_source = _calibrate_thickness_mm(active_recs)
    if thickness_mm is None and thickness_source.startswith(("invalid_layer_phys", "mixed_explicit_and_implicit")):
        warnings.append(f"LAYER_PHYS 板厚数据存在非法值或单位混用（{thickness_source}），已标记待确认")

    # 5. Collect ATTR & PAD_NET maps for COMPONENTs.
    attrs_by_parent: dict[str, dict[str, Any]] = {}
    attr_lines_by_parent: dict[str, dict[str, int]] = {}
    pad_nets_by_comp: dict[str, dict[str, str]] = {}
    for rec in active_recs:
        tp = rec["type"]
        d = rec["data"]
        if not isinstance(d, dict):
            continue
        if tp == "ATTR":
            pid = str(d.get("parentId") or "")
            if pid and d.get("key") is not None:
                key_str = str(d["key"])
                attrs_by_parent.setdefault(pid, {})[key_str] = d.get("value")
                attr_lines_by_parent.setdefault(pid, {})[key_str] = rec["line_no"]
        elif tp == "PAD_NET":
            id_val = rec["id_val"]
            net = str(d.get("padNet") or "").strip()
            if isinstance(id_val, list) and len(id_val) >= 3 and str(id_val[0]) == "PAD_NET":
                comp_id, pad_num = str(id_val[1]), str(id_val[2])
                if net:
                    pad_nets_by_comp.setdefault(comp_id, {})[pad_num] = net
            else:
                comp_id = rec["id"]
                pad_num = str(d.get("padNum") or "")
                if comp_id and pad_num and net:
                    pad_nets_by_comp.setdefault(comp_id, {})[pad_num] = net

    # 6. Build component list, pad geometries & netlist.
    components: list[dict[str, Any]] = []
    pad_geometries: list[dict[str, Any]] = []
    pad_net_pins: list[dict[str, Any]] = []
    net_to_pins: dict[str, list[dict[str, str]]] = {}
    seen_comp_ids: set[str] = set()
    top_smd_count = 0
    bottom_smd_count = 0
    tht_hole_total = 0
    tiny_packages: list[dict[str, str]] = []
    fine_pitch_ics: list[dict[str, Any]] = []
    bga_components: list[dict[str, Any]] = []

    for rec in active_recs:
        if rec["type"] != "COMPONENT" or not isinstance(rec["data"], dict):
            continue
        cid = rec["id"]
        seen_comp_ids.add(cid)
        d = rec["data"]
        cattrs = attrs_by_parent.get(cid, {})
        calines = attr_lines_by_parent.get(cid, {})
        inner_attrs = d.get("attrs") if isinstance(d.get("attrs"), dict) else {}
        # Explicit instance attribute precedence: external ATTR (present) > embedded COMPONENT.attrs (present) > SCH ATTR > DEVICE.attributes.
        instance_attrs: dict[str, Any] = {
            **{k: v for k, v in inner_attrs.items() if _is_attr_present(v)},
            **{k: v for k, v in cattrs.items() if _is_attr_present(v)},
        }

        designator = str(instance_attrs.get("Designator") or "").strip()
        dev_uuid = str(instance_attrs.get("Device") or "").strip()
        fp_uuid = str(instance_attrs.get("Footprint") or "").strip()

        dev_meta = device_metas.get(dev_uuid, {})
        dev_attrs = dev_meta.get("attributes", {}) if isinstance(dev_meta.get("attributes"), dict) else {}
        sym_uuid = str(instance_attrs.get("Symbol") or dev_attrs.get("Symbol") or dev_meta.get("symbol") or "")
        fp_info = _resolve_footprint_info(fp_uuid, dev_uuid, footprint_data, device_metas)

        device_name = str(dev_meta.get("title") or "")
        if not device_name and isinstance(inner_attrs.get("DeviceName"), str):
            try:
                dn = json.loads(inner_attrs["DeviceName"])
                if isinstance(dn, dict):
                    device_name = str(dn.get("name") or "")
            except json.JSONDecodeError:
                device_name = inner_attrs["DeviceName"]

        sch_info = sch_enrichment.get(designator, {})
        if not device_name and sch_info.get("device_name"):
            device_name = sch_info["device_name"]

        footprint_name = fp_info["title"] or str(instance_attrs.get("Supplier Footprint") or dev_attrs.get("Supplier Footprint") or "")
        supplier_fp = str(instance_attrs.get("Supplier Footprint") or dev_attrs.get("Supplier Footprint") or "")
        lcsc = _extract_lcsc(instance_attrs, dev_attrs) or sch_info.get("lcsc")
        if _is_attr_present(cattrs.get("Add into BOM")):
            raw_add_into_bom: Any = cattrs["Add into BOM"]
            bom_err_file = selected["pcb_rel"]
            bom_err_line = calines.get("Add into BOM", rec["line_no"])
        elif _is_attr_present(inner_attrs.get("Add into BOM")):
            raw_add_into_bom = inner_attrs["Add into BOM"]
            bom_err_file = selected["pcb_rel"]
            bom_err_line = rec["line_no"]
        elif _is_attr_present(sch_info.get("add_into_bom")):
            raw_add_into_bom = sch_info["add_into_bom"]
            bom_err_file = str(sch_info.get("add_into_bom_file") or selected["pcb_rel"])
            bom_err_line = int(sch_info.get("add_into_bom_line_no") or rec["line_no"])
        elif _is_attr_present(dev_attrs.get("Add into BOM")):
            raw_add_into_bom = dev_attrs["Add into BOM"]
            bom_err_file = selected["pcb_rel"]
            bom_err_line = device_meta_lines.get(dev_uuid, rec["line_no"])
        else:
            raw_add_into_bom = "yes"
            bom_err_file = selected["pcb_rel"]
            bom_err_line = rec["line_no"]

        add_into_bom, bom_err = _normalize_add_into_bom(raw_add_into_bom)
        if bom_err is not None:
            parse_errors.append(
                {
                    "file": bom_err_file,
                    "line_no": bom_err_line,
                    "reason": (
                        f"器件 {sanitize_untrusted_text(designator or cid, max_len=64)} 的 "
                        f"Add into BOM 值非法：{sanitize_untrusted_text(repr(raw_add_into_bom), max_len=80)}（{bom_err}）"
                    ),
                    "snippet": "",
                }
            )
        value = str(
            instance_attrs.get("Value")
            or sch_info.get("value")
            or dev_attrs.get("Value")
            or dev_attrs.get("Resistance")
            or dev_attrs.get("Capacitance")
            or ""
        ).strip()
        description = str(dev_attrs.get("LCSC Part Name") or sch_info.get("description") or "").strip()

        fp_geom = _analyze_footprint_geometry(fp_info["pads"], footprint_name, device_name)
        role, role_reason = _classify_component_role(
            designator=designator,
            device_name=device_name,
            footprint_name=footprint_name,
            supplier_fp=supplier_fp,
            lcsc=lcsc,
            add_into_bom=add_into_bom,
            value=value,
            fp_geom=fp_geom,
        )

        layer_id = _extract_layer_id(None, d)
        side = "top" if layer_id == 1 else "bottom" if layer_id == 2 else "unknown"
        fitted = role in ("SMD", "THT")

        if role == "SMD":
            if side == "top":
                top_smd_count += 1
            elif side == "bottom":
                bottom_smd_count += 1
        tht_hole_total += fp_geom["tht_pad_count"]

        # Package normalization for 0201/0402/0603/0805/1206 checks.
        package = supplier_fp or footprint_name
        if fitted and TINY_PACKAGE_RE.search(f"{package} {footprint_name} {device_name}"):
            tiny_packages.append({"designator": designator, "package": package, "device_name": device_name})

        if fitted and fp_geom["is_bga"]:
            bga_components.append(
                {
                    "designator": designator,
                    "package": package,
                    "device_name": device_name,
                    "min_pitch_mm": fp_geom["min_pitch_mm"],
                    "min_pad_mm": fp_geom["min_bga_pad_mm"],
                }
            )
        elif fitted and fp_geom["pad_count"] >= 6 and fp_geom["min_pitch_mm"] is not None:
            if fp_geom["min_pitch_mm"] <= 0.45:
                fine_pitch_ics.append(
                    {
                        "designator": designator,
                        "package": package,
                        "device_name": device_name,
                        "pad_count": fp_geom["pad_count"],
                        "min_pitch_mm": fp_geom["min_pitch_mm"],
                    }
                )

        # Resolve pin connections & world-space pad geometries.
        # DNP (and any padded NON_BOM) components are excluded from BOM/cost/net_to_pins,
        # but their physical PCB copper pads still exist on the board and must participate in DFM checks.
        pin_name_map = sch_info.get("pin_names") or pcb_symbol_pins.get(sym_uuid) or {}
        comp_pad_nets = pad_nets_by_comp.get(cid, {})
        comp_des = designator or cid
        if fitted or role == "DNP" or fp_info["pads"]:
            for pad in fp_info["pads"]:
                if not isinstance(pad, dict):
                    continue
                pnum = str(pad.get("num") or "").strip()
                pg = _transform_pad_geometry(
                    comp_des,
                    d,
                    layer_id,
                    pad,
                    comp_pad_nets.get(pnum, ""),
                    fitted=fitted,
                    fp_origin_x=float(fp_info.get("origin_x") or 0.0),
                    fp_origin_y=float(fp_info.get("origin_y") or 0.0),
                )
                if pg is not None:
                    pad_geometries.append(pg)
        pins: list[dict[str, str]] = []
        for pnum, net_name in sorted(comp_pad_nets.items()):
            pname = pin_name_map.get(pnum, pnum)
            pins.append({"pin_number": pnum, "pin_name": pname, "net": net_name})
            pad_net_pins.append(
                {
                    "component_id": cid,
                    "designator": comp_des,
                    "pad_num": pnum,
                    "pin_id": f"{comp_des}.{pnum}" if pnum else comp_des,
                    "net": net_name,
                    "fitted": fitted,
                }
            )
            if fitted:
                net_to_pins.setdefault(net_name, []).append(
                    {
                        "designator": designator,
                        "device_name": device_name,
                        "pin_number": pnum,
                        "pin_name": pname,
                    }
                )

        components.append(
            {
                "component_id": cid,
                "designator": designator or cid,
                "device_name": device_name,
                "footprint": footprint_name,
                "package": package,
                "lcsc": lcsc,
                "value": value,
                "description": description,
                "side": side,
                "assembly_role": role,
                "role_reason": role_reason,
                "fitted": fitted,
                "pad_count": fp_geom["pad_count"],
                "smd_pad_count": fp_geom["smd_pad_count"],
                "tht_pad_count": fp_geom["tht_pad_count"],
                "min_pitch_mm": fp_geom["min_pitch_mm"],
                "is_bga": fp_geom["is_bga"],
                "min_bga_pad_mm": fp_geom["min_bga_pad_mm"],
                "pins": pins,
            }
        )

    # Preserve orphaned PAD_NET entries referencing missing COMPONENT records so DFM-04 never hides them.
    for orphan_cid, comp_pad_nets in sorted(pad_nets_by_comp.items()):
        if orphan_cid in seen_comp_ids:
            continue
        for pnum, net_name in sorted(comp_pad_nets.items()):
            pad_net_pins.append(
                {
                    "component_id": orphan_cid,
                    "designator": orphan_cid,
                    "pad_num": pnum,
                    "pin_id": f"{orphan_cid}.{pnum}" if pnum else orphan_cid,
                    "net": net_name,
                    "fitted": False,
                }
            )

    components.sort(key=lambda c: (c["designator"], c["component_id"]))

    if top_smd_count > 0 and bottom_smd_count > 0:
        mounting_sides = "both"
    elif top_smd_count > 0:
        mounting_sides = "top"
    elif bottom_smd_count > 0:
        mounting_sides = "bottom"
    else:
        mounting_sides = "none"

    area_m2 = (
        (raw_width_mm * raw_height_mm) / 1_000_000.0
        if (raw_width_mm is not None and raw_height_mm is not None and raw_width_mm > 0 and raw_height_mm > 0)
        else None
    )
    total_drills = via_count + tht_hole_total
    drill_density = round(total_drills / area_m2, 1) if (area_m2 and area_m2 > 0) else None

    min_ic_pitch_mm = min((x["min_pitch_mm"] for x in fine_pitch_ics if x["min_pitch_mm"]), default=None)
    min_bga_pitch_mm = min((x["min_pitch_mm"] for x in bga_components if x["min_pitch_mm"]), default=None)
    min_bga_pad_mm = min((x["min_pad_mm"] for x in bga_components if x["min_pad_mm"]), default=None)

    has_panel_doc = len(panels_map) > 0 and any(p.suffix.lower() == ".epan2" for p in doc_files)

    if parse_errors:
        status = "error"
    elif (
        not canvas_unit_valid
        or canvas_unit_defaulted
        or width_mm is None
        or height_mm is None
        or (thickness_mm is None and thickness_source.startswith(("invalid_layer_phys", "mixed_explicit_and_implicit")))
    ):
        status = "warning"
    else:
        status = "ok"

    result: dict[str, Any] = {
        "status": status,
        "project_uuid": project_uuid,
        "project_name": project_name,
        "selected_board": {
            "board_id": selected["board_id"],
            "board_title": selected["board_title"],
            "pcb_uuid": selected["pcb_uuid"],
            "pcb_title": selected["pcb_title"],
            "pcb_file": selected["pcb_rel"],
        },
        "board_count": len(pcb_targets),
        "canvas": {
            "unit": canvas_unit,
            "unit_valid": canvas_unit_valid,
            "unit_defaulted": canvas_unit_defaulted,
            "unit_source": canvas_unit_source,
        },
        "geometry": {
            "width_mm": width_mm,
            "height_mm": height_mm,
            "raw_width_mm": raw_width_mm,
            "raw_height_mm": raw_height_mm,
            "area_m2": round(area_m2, 6) if area_m2 is not None else None,
            "outline_source": outline_source,
            "thickness_mm": thickness_mm,
            "thickness_source": thickness_source,
        },
        "layers": {
            "declared_copper_count": len(declared_copper),
            "effective_copper_count": len(effective_copper),
            "declared_copper_layers": sorted(declared_copper.values(), key=lambda x: x["layer_id"]),
            "empty_copper_layers": sorted(empty_copper, key=lambda x: x["layer_id"]),
        },
        "assembly": {
            "mounting_sides": mounting_sides,
            "top_smd_count": top_smd_count,
            "bottom_smd_count": bottom_smd_count,
            "smd_count": sum(1 for c in components if c["assembly_role"] == "SMD"),
            "tht_count": sum(1 for c in components if c["assembly_role"] == "THT"),
            "dnp_count": sum(1 for c in components if c["assembly_role"] == "DNP"),
            "non_bom_count": sum(1 for c in components if c["assembly_role"] == "NON_BOM"),
            "panelize_enabled": panelize_on,
            "has_panel_document": has_panel_doc,
        },
        "process_features": {
            "tiny_packages": tiny_packages,
            "fine_pitch_ics": fine_pitch_ics,
            "bga_components": bga_components,
            "min_ic_pitch_mm": min_ic_pitch_mm,
            "min_bga_pitch_mm": min_bga_pitch_mm,
            "min_bga_pad_mm": min_bga_pad_mm,
            "via_count": via_count,
            "tht_hole_count": tht_hole_total,
            "total_drill_count": total_drills,
            "drill_density_per_m2": drill_density,
            "min_trace_width_mil": round(min_trace_width_mil, 3) if min_trace_width_mil is not None else None,
        },
        "components": components,
        "netlist": net_to_pins,
        "pcb_geometry": {
            "outline_segments": outline_segments,
            "outline_primitives": outline_primitives,
            "unverified_outline_primitives": unverified_outline_primitives,
            "pad_geometries": pad_geometries,
            "pad_net_pins": pad_net_pins,
            "via_geometries": via_geometries,
            "tracks_by_net": tracks_by_net,
            "pours_by_net": pours_by_net,
            "unverified_arcs": unverified_arcs,
            "unverified_tracks": unverified_tracks,
            "copper_stack_order": copper_stack,
        },
        "untrusted_comments": untrusted_comments[:50],
        "parse_errors": parse_errors,
        "warnings": warnings,
    }
    if include_project_root:
        result["project_root"] = str(root)
    return result
