"""Read-only offline SQLite catalog lookup and non-downgrading Basic R/C candidate search."""

from __future__ import annotations

import contextlib
import math
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .resources import default_catalog_path, open_catalog_path

DEFAULT_CATALOG_PATH = default_catalog_path()

FRESHNESS_FRESH = "fresh_<=6mo"
FRESHNESS_STALE = "stale_or_unknown_crawl"
FRESHNESS_UNKNOWN_CRAWL = "unknown_crawl_date"

DIELECTRIC_RANK: dict[str, int] = {
    "C0G": 4,
    "NP0": 4,
    "X7R": 3,
    "X6S": 2,
    "X5R": 2,
    "Y5V": 1,
    "Z5U": 1,
}


def _has_valid_http_url(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    url = raw.strip()
    if not url or any(ch.isspace() for ch in url):
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def is_part_verified(part: dict[str, Any] | None) -> bool:
    """Return True only when a catalog entry has CN verified status AND a valid http(s):// source_url."""
    if not part:
        return False
    if str(part.get("cn_verified_status") or "").strip().lower() != "verified":
        return False
    return _has_valid_http_url(part.get("source_url"))


def is_part_fresh_verified(part: dict[str, Any] | None) -> bool:
    """Return True only when a part is CN verified with a valid URL AND freshness == 'fresh_<=6mo'."""
    if not is_part_verified(part):
        return False
    return str(part.get("freshness") or "").strip() == FRESHNESS_FRESH  # type: ignore[union-attr]


def freshness_rank(part: dict[str, Any] | None) -> int:
    """Deterministic evidence ranking for candidate sorting (lower is better).

    0 = verified + valid URL + fresh_<=6mo
    1 = verified + valid URL + stale_or_unknown_crawl
    2 = verified + valid URL + unknown_crawl_date / missing freshness
    3 = unverified / pending_login / pending_source / untagged
    """
    if not is_part_verified(part):
        return 3
    fr = str(part.get("freshness") or "").strip()  # type: ignore[union-attr]
    if fr == FRESHNESS_FRESH:
        return 0
    if fr == FRESHNESS_STALE:
        return 1
    return 2


def describe_freshness_note(
    part: dict[str, Any] | None,
    *,
    snapshot_built_at: str | None = None,
) -> str | None:
    """Return an honest Chinese warning when a verified record has stale or missing crawl date.

    Freshness tags are evaluated statically against the offline snapshot's `built_at` date,
    never recalculated dynamically against the host system clock.
    """
    if not part:
        return None
    fr = str(part.get("freshness") or "").strip()
    crawl = str(part.get("page_crawl_date") or "").strip()
    if fr == FRESHNESS_STALE:
        date_txt = f"抓取日 {crawl}" if crawl else "抓取日期未知/陈旧"
        if snapshot_built_at:
            return (
                f"来源页{date_txt}（freshness={FRESHNESS_STALE}，以离线快照构建日 {snapshot_built_at} "
                "静态参照超 6 个月或抓期不明），下单前请在立创商城页二次确认库别与参数"
            )
        return (
            f"来源页{date_txt}（freshness={FRESHNESS_STALE}，以离线快照构建日静态参照超 6 个月或抓期不明，"
            "不随当前日期动态重算），下单前请在立创商城页二次确认库别与参数"
        )
    if fr == FRESHNESS_UNKNOWN_CRAWL:
        return (
            f"来源页缺少抓取日期（freshness={FRESHNESS_UNKNOWN_CRAWL}，静态离线快照），"
            "下单前请在立创商城页二次确认库别与参数"
        )
    if not fr and is_part_verified(part):
        return (
            "来源页缺少 freshness/抓取日期标签（freshness=missing，静态离线快照），"
            "下单前请在立创商城页二次确认库别与参数"
        )
    return None


def _close_value(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return False
    if a == 0.0 and b == 0.0:
        return True
    return math.isclose(a, b, rel_tol=1e-4, abs_tol=1e-15)


class OfflineCatalog:
    """Strictly read-only wrapper around the packaged or custom catalog_snapshot.sqlite."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._exit_stack = contextlib.ExitStack()
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        try:
            resolved = self._exit_stack.enter_context(open_catalog_path(db_path))
            self.db_path = resolved
            uri = f"{self.db_path.as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            self._conn = conn
            conn.execute("SELECT 1 FROM parts LIMIT 1").fetchone()
            conn.execute("SELECT 1 FROM metadata LIMIT 1").fetchone()
        except sqlite3.Error as exc:
            db_label = getattr(self, "db_path", db_path)
            self.close()
            raise ValueError(f"离线库快照无效或损坏（{db_label}）：{exc}") from exc
        except Exception:
            self.close()
            raise

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise sqlite3.ProgrammingError("Cannot operate on a closed OfflineCatalog database.")
        return self._conn

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        conn = self._conn
        self._conn = None
        try:
            if conn is not None:
                conn.close()
        finally:
            self._exit_stack.close()

    def __enter__(self) -> "OfflineCatalog":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def metadata(self) -> dict[str, str]:
        rows = self._require_conn().execute("SELECT key, value FROM metadata").fetchall()
        meta = {row["key"]: row["value"] for row in rows}
        built_at = meta.get("built_at", "unknown")
        meta["freshness_reference_note"] = (
            f"freshness 标记（含 fresh_<=6mo）均以离线库快照构建日（{built_at}）为静态参照基准，"
            "不随当前系统日期动态重算；下单前请在立创商城页二次确认实时库别与参数。"
        )
        return meta

    def get_part(self, lcsc: str | None) -> dict[str, Any] | None:
        if not lcsc:
            return None
        row = self._require_conn().execute("SELECT * FROM parts WHERE lcsc = ?", (lcsc.strip().upper(),)).fetchone()
        return dict(row) if row is not None else None

    def find_basic_rc_candidates(
        self,
        orig_part: dict[str, Any],
        allow_package_downsize: bool = False,
        overrides: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Find Basic library R/C parts matching nominal value & package without electrical downgrade.

        Strictly rejects any downgrade in:
        - package (unless allow_package_downsize=True, which guardrails inspect separately)
        - nominal resistance / capacitance
        - tolerance_pct (candidate must be <= original)
        - voltage_v (candidate must be >= original)
        - power_mw (candidate must be >= original for resistors)
        - dielectric class (C0G/NP0 > X7R > X5R > Y5V; candidate rank must be >= original)
        - capacitor chemistry (never suggests MLCC directly for TANTALUM/ELECTROLYTIC without flagging)

        Respects user-supplied `overrides` ({LCSC: 'basic'|'extended'}) when filtering candidate libraries.
        Note: candidates with unverified evidence status may still be returned for parameter-match inspection;
        callers (e.g. guardrails) must gate automatic swaps and verified savings on `is_part_verified()`.
        """
        cat = orig_part.get("category")
        if cat not in ("resistor", "capacitor"):
            return []

        ov = {k.strip().upper(): v.strip().lower() for k, v in (overrides or {}).items()}
        pkg = str(orig_part.get("package") or "").upper()
        if allow_package_downsize:
            rows = self._require_conn().execute(
                "SELECT * FROM parts WHERE category = ?", (cat,)
            ).fetchall()
        else:
            rows = self._require_conn().execute(
                "SELECT * FROM parts WHERE category = ? AND package = ?",
                (cat, pkg),
            ).fetchall()

        matches: list[dict[str, Any]] = []
        for row in rows:
            cand = dict(row)
            cand_lcsc = str(cand["lcsc"]).strip().upper()
            eff_lib = ov.get(cand_lcsc, str(cand.get("library") or "").strip().lower())
            if eff_lib != "basic":
                continue
            if cand_lcsc == str(orig_part.get("lcsc") or "").strip().upper():
                continue
            if cat == "resistor":
                if not _close_value(orig_part.get("value_ohms"), cand.get("value_ohms")):
                    continue
                if not self._non_downgrade_resistor(orig_part, cand):
                    continue
            else:
                if not _close_value(orig_part.get("value_farads"), cand.get("value_farads")):
                    continue
                if not self._non_downgrade_capacitor(orig_part, cand):
                    continue
            if cand_lcsc in ov:
                cand["library"] = eff_lib
            matches.append(cand)

        # Deterministic ranking: prefer fresh_<=6mo verified first, then stale/unknown verified,
        # then unverified; tie-break by tighter tolerance, higher voltage, lower LCSC.
        matches.sort(
            key=lambda c: (
                freshness_rank(c),
                c.get("tolerance_pct") if c.get("tolerance_pct") is not None else 999.0,
                -(c.get("voltage_v") or 0.0),
                c["lcsc"],
            )
        )
        return matches

    @staticmethod
    def _non_downgrade_resistor(orig: dict[str, Any], cand: dict[str, Any]) -> bool:
        for req in ("tolerance_pct", "power_mw"):
            if orig.get(req) is None or cand.get(req) is None:
                return False
        if float(cand["tolerance_pct"]) > float(orig["tolerance_pct"]):
            return False
        if float(cand["power_mw"]) < float(orig["power_mw"]):
            return False
        if orig.get("voltage_v") is not None:
            if cand.get("voltage_v") is None or float(cand["voltage_v"]) < float(orig["voltage_v"]):
                return False
        return True

    @staticmethod
    def _non_downgrade_capacitor(orig: dict[str, Any], cand: dict[str, Any]) -> bool:
        # Never blindly treat MLCC as an equivalent drop-in for Tantalum/Electrolytic.
        orig_ctype = str(orig.get("cap_type") or "").upper()
        cand_ctype = str(cand.get("cap_type") or "").upper()
        if orig_ctype and cand_ctype and orig_ctype != cand_ctype:
            return False
        for req in ("tolerance_pct", "voltage_v", "dielectric"):
            if orig.get(req) is None or cand.get(req) is None:
                return False
        if float(cand["tolerance_pct"]) > float(orig["tolerance_pct"]):
            return False
        if float(cand["voltage_v"]) < float(orig["voltage_v"]):
            return False
        orig_rank = DIELECTRIC_RANK.get(str(orig["dielectric"]).upper(), 0)
        cand_rank = DIELECTRIC_RANK.get(str(cand["dielectric"]).upper(), 0)
        if orig_rank == 0 or cand_rank < orig_rank:
            return False
        return True
