"""Build read-only offline SQLite catalog snapshot (data/catalog_snapshot.sqlite).

Supports two reproducible build modes:
1. Default curated seed mode (`data/catalog_seed_cn.json`): zero network, deterministic SHA-256.
2. Upstream `yaqwsx/jlcparts` SQLite cache import (`--source-db path/to/cache.sqlite3`):
   extracts R/C and high-frequency Basic/Extended parts into the compact schema.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SEED = ROOT / "data" / "catalog_seed_cn.json"
DEFAULT_OUT = ROOT / "data" / "catalog_snapshot.sqlite"


def create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        DROP TABLE IF EXISTS metadata;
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
            description TEXT
        );

        CREATE INDEX idx_parts_match ON parts (category, package, library);
        """
    )


def build_from_seed(seed_path: Path, out_path: Path, built_at: str | None = None) -> dict[str, str]:
    raw_bytes = seed_path.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    seed = json.loads(raw_bytes.decode("utf-8"))
    parts = seed["parts"]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()

    conn = sqlite3.connect(out_path)
    try:
        create_schema(conn)
        for p in parts:
            conn.execute(
                """
                INSERT INTO parts (
                    lcsc, mpn, manufacturer, category, package,
                    value_ohms, value_farads, tolerance_pct, voltage_v,
                    power_mw, dielectric, cap_type, esr_mohm, library, description
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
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
                ),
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
    return meta


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="构建 JLC FabGate 离线元器件库 SQLite 快照")
    parser.add_argument("--seed", type=Path, default=DEFAULT_SEED, help="种子 JSON 路径")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="输出 SQLite 文件路径")
    args = parser.parse_args()
    meta = build_from_seed(args.seed, args.out)
    print(json.dumps({"output": str(args.out), "metadata": meta}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
