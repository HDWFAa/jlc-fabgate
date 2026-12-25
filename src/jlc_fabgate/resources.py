"""Stdlib-only loader for packaged runtime rules JSON and offline SQLite catalog snapshot."""

from __future__ import annotations

import importlib.resources
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

PACKAGED_RULES_FILENAME = "rules_2026_cn.json"
PACKAGED_CATALOG_FILENAME = "catalog_snapshot.sqlite"
_DATA_PACKAGE = "jlc_fabgate.data"


def default_rules_path() -> Path:
    """Return the unpacked default path of the packaged CN rules JSON."""
    return Path(__file__).resolve().parent / "data" / PACKAGED_RULES_FILENAME


def default_catalog_path() -> Path:
    """Return the unpacked default path of the packaged offline SQLite catalog snapshot."""
    return Path(__file__).resolve().parent / "data" / PACKAGED_CATALOG_FILENAME


def _resolve_custom_file(raw: Path | str, label: str) -> Path:
    """Validate an explicit custom file path (rejects NUL, blank, missing, or directories)."""
    if isinstance(raw, Path):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw
    else:
        raise ValueError(f"{label} 必须是字符串或 Path，当前类型：{type(raw).__name__}")
    if "\x00" in text:
        raise ValueError(f"{label} 包含非法空字符（NUL）")
    cleaned = text.strip()
    if not cleaned:
        raise ValueError(f"{label} 不能为空")
    p = Path(cleaned)
    if not p.exists():
        raise FileNotFoundError(f"{label}不存在：{p}")
    if not p.is_file():
        raise ValueError(f"{label}必须是普通文件，不能是目录：{p}")
    return p


def read_rules_bytes(rules_path: Path | str | None = None) -> bytes:
    """Read raw bytes of a custom rules file or the packaged rules JSON resource."""
    if rules_path is not None:
        return _resolve_custom_file(rules_path, "规则文件").read_bytes()
    return importlib.resources.files(_DATA_PACKAGE).joinpath(PACKAGED_RULES_FILENAME).read_bytes()


def read_rules_json(rules_path: Path | str | None = None) -> dict[str, Any]:
    """Decode and return a rules JSON object using UTF-8-SIG."""
    data = json.loads(read_rules_bytes(rules_path).decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("规则文件顶层必须是 JSON 对象")
    return data


def read_catalog_bytes(catalog_path: Path | str | None = None) -> bytes:
    """Read raw bytes of a custom SQLite snapshot or the packaged catalog resource."""
    if catalog_path is not None:
        return _resolve_custom_file(catalog_path, "离线库快照").read_bytes()
    return importlib.resources.files(_DATA_PACKAGE).joinpath(PACKAGED_CATALOG_FILENAME).read_bytes()


@contextmanager
def open_catalog_path(catalog_path: Path | str | None = None) -> Iterator[Path]:
    """Yield a real filesystem Path for read-only SQLite access (supports zipimport extraction)."""
    if catalog_path is not None:
        yield _resolve_custom_file(catalog_path, "离线库快照").resolve()
        return
    resource = importlib.resources.files(_DATA_PACKAGE).joinpath(PACKAGED_CATALOG_FILENAME)
    with importlib.resources.as_file(resource) as path:
        yield path.resolve()
