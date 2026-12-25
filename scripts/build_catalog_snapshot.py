"""Build & verify read-only offline SQLite catalog snapshot (src/jlc_fabgate/data/catalog_snapshot.sqlite).

Guarantees:
- Normalizes `data/catalog_seed_cn.json` line endings to LF before hashing `source_sha256`
  so Windows and POSIX checkouts produce identical deterministic digests.
- `--check` verifies an existing committed snapshot read-only (`mode=ro`, `uri=True`)
  against every row in the seed JSON without modifying the snapshot on disk.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SEED = ROOT / "data" / "catalog_seed_cn.json"
DEFAULT_OUT = ROOT / "src" / "jlc_fabgate" / "data" / "catalog_snapshot.sqlite"

PART_COLUMNS = (
    "lcsc",
    "mpn",
    "manufacturer",
    "category",
    "package",
    "value_ohms",
    "value_farads",
    "tolerance_pct",
    "voltage_v",
    "power_mw",
    "dielectric",
    "cap_type",
    "esr_mohm",
    "library",
    "description",
    "cn_verified_status",
    "verified_date",
    "source_url",
    "freshness",
    "page_crawl_date",
)


def _norm_optional_text(val: Any) -> str | None:
    if val is None:
        return None
    text = str(val).strip()
    return text or None


def read_seed_normalized_lf(seed_path: Path) -> tuple[bytes, bool]:
    """Read seed file bytes, returning (lf_normalized_bytes, had_crlf)."""
    raw = seed_path.read_bytes()
    had_crlf = b"\r\n" in raw
    lf_bytes = raw.replace(b"\r\n", b"\n")
    return lf_bytes, had_crlf


def normalize_seed_part(p: dict[str, Any]) -> tuple[Any, ...]:
    """Normalize a seed part dict into the exact SQLite row tuple."""
    verified_date = p.get("verified_date") or p.get("checked_date")
    return (
        str(p["lcsc"]).strip().upper(),
        str(p["mpn"]),
        p.get("manufacturer"),
        str(p["category"]).lower(),
        str(p["package"]).upper(),
        p.get("value_ohms"),
        p.get("value_farads"),
        p.get("tolerance_pct"),
        p.get("voltage_v"),
        p.get("power_mw"),
        p.get("dielectric"),
        p.get("cap_type"),
        p.get("esr_mohm"),
        str(p["library"]).lower(),
        p.get("description", ""),
        _norm_optional_text(p.get("cn_verified_status")),
        _norm_optional_text(verified_date),
        _norm_optional_text(p.get("source_url")),
        _norm_optional_text(p.get("freshness")),
        _norm_optional_text(p.get("page_crawl_date")),
    )


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS metadata;
        DROP TABLE IF EXISTS catalog_meta;
        DROP TABLE IF EXISTS parts;

        CREATE TABLE metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE catalog_meta (
            source_name TEXT NOT NULL,
            built_at TEXT NOT NULL,
            part_count INTEGER NOT NULL,
            basic_count INTEGER NOT NULL,
            extended_count INTEGER NOT NULL,
            source_sha256 TEXT NOT NULL,
            schema_version TEXT NOT NULL,
            disclaimer TEXT NOT NULL
        );

        CREATE TABLE parts (
            lcsc TEXT PRIMARY KEY,
            mpn TEXT NOT NULL,
            manufacturer TEXT,
            category TEXT NOT NULL,
            package TEXT NOT NULL,
            value_ohms REAL,
            value_farads REAL,
            tolerance_pct REAL,
            voltage_v REAL,
            power_mw REAL,
            dielectric TEXT,
            cap_type TEXT,
            esr_mohm REAL,
            library TEXT NOT NULL CHECK (library IN ('basic', 'extended')),
            description TEXT,
            cn_verified_status TEXT,
            verified_date TEXT,
            source_url TEXT,
            freshness TEXT,
            page_crawl_date TEXT
        );

        CREATE INDEX idx_parts_match ON parts (category, package, library);
        """
    )


def _verify_sqlite_integrity_and_count(db_path: Path, expected_count: int) -> None:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check 失败：{integrity}")
        actual_count = int(conn.execute("SELECT COUNT(*) FROM parts").fetchone()[0])
        if actual_count != expected_count:
            raise RuntimeError(f"SQLite 行数校验失败：actual={actual_count} vs expected={expected_count}")
    finally:
        conn.close()


def _status_counts(parts: list[dict[str, Any]]) -> dict[str, str]:
    verified = 0
    pending_login = 0
    pending_source = 0
    legacy_untagged = 0
    for p in parts:
        st = _norm_optional_text(p.get("cn_verified_status"))
        if st is None:
            legacy_untagged += 1
        elif st.lower() == "verified":
            verified += 1
        elif st.lower() == "pending_login":
            pending_login += 1
        elif st.lower() == "pending_source":
            pending_source += 1
    return {
        "verified_count": str(verified),
        "pending_login_count": str(pending_login),
        "pending_source_count": str(pending_source),
        "legacy_untagged_count": str(legacy_untagged),
    }


def _freshness_counts(parts: list[dict[str, Any]]) -> dict[str, str]:
    fresh_verified = 0
    stale_crawl = 0
    unknown_crawl = 0
    freshness_untagged = 0
    for p in parts:
        st = (_norm_optional_text(p.get("cn_verified_status")) or "").lower()
        fr = _norm_optional_text(p.get("freshness"))
        if fr == "fresh_<=6mo":
            if st == "verified":
                fresh_verified += 1
        elif fr == "stale_or_unknown_crawl":
            stale_crawl += 1
        elif fr == "unknown_crawl_date":
            unknown_crawl += 1
        else:
            freshness_untagged += 1
    return {
        "fresh_verified_count": str(fresh_verified),
        "stale_crawl_count": str(stale_crawl),
        "unknown_crawl_count": str(unknown_crawl),
        "freshness_untagged_count": str(freshness_untagged),
    }


def build_from_seed(seed_path: Path, out_path: Path, built_at: str | None = None) -> dict[str, str]:
    lf_bytes, _ = read_seed_normalized_lf(seed_path)
    source_sha256 = hashlib.sha256(lf_bytes).hexdigest()
    seed = json.loads(lf_bytes.decode("utf-8"))
    parts = seed["parts"]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent,
            prefix=f".{out_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)

        conn = sqlite3.connect(tmp_path)
        try:
            create_schema(conn)
            placeholders = ", ".join("?" for _ in PART_COLUMNS)
            col_sql = ", ".join(PART_COLUMNS)
            for p in parts:
                conn.execute(
                    f"INSERT INTO parts ({col_sql}) VALUES ({placeholders})",
                    normalize_seed_part(p),
                )
            ts = built_at or seed.get("verified_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
            meta = {
                "schema_version": str(seed.get("schema_version", "1.0")),
                "built_at": str(ts),
                "source_name": str(seed.get("source_name", seed_path.name)),
                "source_sha256": source_sha256,
                "part_count": str(len(parts)),
                "basic_count": str(sum(1 for p in parts if str(p["library"]).lower() == "basic")),
                "extended_count": str(sum(1 for p in parts if str(p["library"]).lower() == "extended")),
                **_status_counts(parts),
                **_freshness_counts(parts),
                "disclaimer": str(seed.get("disclaimer", "")),
            }
            conn.executemany("INSERT INTO metadata (key, value) VALUES (?, ?)", list(meta.items()))
            conn.execute(
                """
                INSERT INTO catalog_meta (
                    source_name, built_at, part_count, basic_count,
                    extended_count, source_sha256, schema_version, disclaimer
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    meta["source_name"],
                    meta["built_at"],
                    int(meta["part_count"]),
                    int(meta["basic_count"]),
                    int(meta["extended_count"]),
                    meta["source_sha256"],
                    meta["schema_version"],
                    meta["disclaimer"],
                ),
            )
            conn.commit()
        finally:
            conn.close()

        _verify_sqlite_integrity_and_count(tmp_path, len(parts))
        os.replace(tmp_path, out_path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return meta


def verify_snapshot_matches_seed(
    seed_path: Path, db_path: Path, *, require_lf_on_disk: bool = True
) -> dict[str, Any]:
    """Read-only verification that `db_path` matches every record and LF SHA-256 of `seed_path`."""
    errors: list[str] = []
    if not seed_path.exists():
        return {"ok": False, "errors": [f"种子文件不存在：{seed_path}"]}
    lf_bytes, had_crlf = read_seed_normalized_lf(seed_path)
    if require_lf_on_disk and had_crlf:
        errors.append(f"种子文件存在 CRLF 行尾，应统一规范为 LF：{seed_path}")
    seed_sha256 = hashlib.sha256(lf_bytes).hexdigest()
    seed = json.loads(lf_bytes.decode("utf-8"))
    seed_parts = seed.get("parts") or []
    expected_by_lcsc = {row[0]: row for row in (normalize_seed_part(p) for p in seed_parts)}
    lib_idx = PART_COLUMNS.index("library")
    expected_basic = sum(1 for row in expected_by_lcsc.values() if row[lib_idx] == "basic")
    expected_ext = sum(1 for row in expected_by_lcsc.values() if row[lib_idx] == "extended")

    if not db_path.exists():
        errors.append(f"离线库快照不存在：{db_path}")
        return {
            "ok": False,
            "db_exists": False,
            "seed_sha256": seed_sha256,
            "seed_has_crlf": had_crlf,
            "errors": errors,
        }

    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    mismatches: list[dict[str, Any]] = []
    integrity = "error"
    db_sha = ""
    db_part_count = 0
    db_basic = 0
    db_ext = 0
    try:
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        if integrity != "ok":
            errors.append(f"PRAGMA integrity_check 失败：{integrity}")

        meta_rows = {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM metadata").fetchall()}
        cmeta = conn.execute(
            "SELECT source_name, built_at, part_count, basic_count, extended_count, source_sha256, schema_version, disclaimer FROM catalog_meta LIMIT 1"
        ).fetchone()
        if not cmeta:
            errors.append("catalog_meta 表为空")
        else:
            db_part_count = int(cmeta[2])
            db_basic = int(cmeta[3])
            db_ext = int(cmeta[4])
            db_sha = str(cmeta[5])
            if db_sha != seed_sha256:
                errors.append(f"catalog_meta.source_sha256 不匹配：db={db_sha} vs seed_lf={seed_sha256}")
            if meta_rows.get("source_sha256") != seed_sha256:
                errors.append(f"metadata.source_sha256 不匹配：meta={meta_rows.get('source_sha256')} vs seed_lf={seed_sha256}")
            if db_part_count != len(expected_by_lcsc):
                errors.append(f"part_count 不匹配：db={db_part_count} vs seed={len(expected_by_lcsc)}")
            if db_basic != expected_basic or db_ext != expected_ext:
                errors.append(f"basic/extended 计数不匹配：db=({db_basic},{db_ext}) vs seed=({expected_basic},{expected_ext})")
            expected_fresh = _freshness_counts(seed_parts)
            for fkey, fval in expected_fresh.items():
                if meta_rows.get(fkey) != fval:
                    errors.append(f"metadata.{fkey} 不匹配：meta={meta_rows.get(fkey)} vs seed={fval}")

        col_sql = ", ".join(PART_COLUMNS)
        db_rows = conn.execute(f"SELECT {col_sql} FROM parts").fetchall()
        actual_by_lcsc = {str(r[0]): tuple(r) for r in db_rows}
        all_keys = sorted(set(expected_by_lcsc) | set(actual_by_lcsc))
        for lcsc in all_keys:
            exp = expected_by_lcsc.get(lcsc)
            act = actual_by_lcsc.get(lcsc)
            if exp is None:
                mismatches.append({"lcsc": lcsc, "issue": "extra_in_db"})
            elif act is None:
                mismatches.append({"lcsc": lcsc, "issue": "missing_in_db"})
            elif exp != act:
                diff_cols = [
                    PART_COLUMNS[idx]
                    for idx in range(len(PART_COLUMNS))
                    if exp[idx] != act[idx]
                ]
                mismatches.append({"lcsc": lcsc, "issue": "value_mismatch", "columns": diff_cols})
        if mismatches:
            errors.append(f"parts 表与种子存在 {len(mismatches)} 处差异")
    finally:
        conn.close()

    return {
        "ok": not errors,
        "db_exists": True,
        "integrity_check": integrity,
        "seed_sha256": seed_sha256,
        "db_source_sha256": db_sha,
        "seed_sha256_matches": bool(db_sha and db_sha == seed_sha256),
        "seed_has_crlf": had_crlf,
        "seed_part_count": len(expected_by_lcsc),
        "db_part_count": db_part_count,
        "mismatch_count": len(mismatches),
        "mismatch_sample": mismatches[:5],
        "errors": errors,
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="构建或只读校验 JLC FabGate 离线元器件库 SQLite 快照")
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED, help="种子 JSON 路径")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="输出/待校验 SQLite 文件路径")
    parser.add_argument("--check", action="store_true", help="只读校验已有快照与种子 LF SHA-256 及逐条记录一致（不修改文件）")
    parser.add_argument("--normalize-seed-lf", action="store_true", help="构建前将种子文件行尾写回为 LF")
    args = parser.parse_args()

    if args.check:
        report = verify_snapshot_matches_seed(args.seed, args.out, require_lf_on_disk=True)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    if args.normalize_seed_lf:
        lf_bytes, had_crlf = read_seed_normalized_lf(args.seed)
        if had_crlf:
            args.seed.write_bytes(lf_bytes)

    meta = build_from_seed(args.seed, args.out)
    print(json.dumps({"output": str(args.out), "metadata": meta}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
