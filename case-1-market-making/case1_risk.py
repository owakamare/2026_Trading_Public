from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class SymbolRiskLimits:
    max_order_size: int
    max_open_orders: int
    max_outstanding_volume: int
    max_absolute_position: int


def find_repo_risk_file(start: Path | None = None) -> Path:
    cwd = (start or Path.cwd()).resolve()
    for candidate in [cwd, *cwd.parents]:
        path = candidate / "risk.yaml"
        if path.exists():
            return path
    raise FileNotFoundError("Could not find risk.yaml in the current directory tree.")


def load_risk_limits(path: str | Path | None = None) -> dict[str, SymbolRiskLimits]:
    resolved = find_repo_risk_file() if path is None else Path(path).expanduser().resolve()
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected mapping in {resolved}, got {type(raw).__name__}")

    out: dict[str, SymbolRiskLimits] = {}
    for symbol, payload in raw.items():
        if not isinstance(symbol, str) or not isinstance(payload, dict):
            continue
        out[symbol] = SymbolRiskLimits(
            max_order_size=int(payload["max_order_size"]),
            max_open_orders=int(payload["max_open_orders"]),
            max_outstanding_volume=int(payload["max_outstanding_volume"]),
            max_absolute_position=int(payload["max_absolute_position"]),
        )
    return out


def clamp_requested_limit(requested: int | None, hard_limit: int) -> int:
    if requested is None:
        return hard_limit
    return max(0, min(int(requested), int(hard_limit)))
