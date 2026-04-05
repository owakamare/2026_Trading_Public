from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional


def configure_strategy_logging(
    log_dir: str | Path,
    *,
    logger: Optional[logging.Logger] = None,
    filename: str = "strategy.log",
    level: int = logging.INFO,
) -> Path:
    resolved_log_dir = Path(log_dir)
    resolved_log_dir.mkdir(parents=True, exist_ok=True)
    strategy_log_path = resolved_log_dir / filename

    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(strategy_log_path, encoding="utf-8"),
        ],
        force=True,
    )

    if logger is not None:
        logger.info("Strategy logs will be written to %s", strategy_log_path)

    return strategy_log_path


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in ("password", "secret", "token", "api_key", "apikey"))


def _redact_mapping(data: dict[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, value in data.items():
        if _is_sensitive_key(key):
            redacted[key] = "***REDACTED***" if value not in (None, "") else value
        else:
            redacted[key] = value
    return redacted


def _redact_argv(argv: list[str]) -> list[str]:
    redacted = list(argv)
    pending_sensitive_value = False
    for i, token in enumerate(redacted):
        if pending_sensitive_value:
            redacted[i] = "***REDACTED***"
            pending_sensitive_value = False
            continue
        if not token.startswith("--"):
            continue
        key = token[2:].split("=", 1)[0]
        if not _is_sensitive_key(key):
            continue
        if "=" in token:
            redacted[i] = token.split("=", 1)[0] + "=***REDACTED***"
        else:
            pending_sensitive_value = True
    return redacted


def write_run_metadata(
    log_dir: str | Path,
    *,
    args: Optional[dict[str, Any]] = None,
    argv: Optional[list[str]] = None,
    logger: Optional[logging.Logger] = None,
    filename: str = "run_params.json",
) -> Path:
    resolved_log_dir = Path(log_dir)
    resolved_log_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = resolved_log_dir / filename
    payload = {
        "created_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "cwd": os.getcwd(),
        "argv": _redact_argv(list(sys.argv if argv is None else argv)),
        "args": _redact_mapping(dict(args or {})),
    }
    metadata_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if logger is not None:
        logger.info("Run parameters will be written to %s", metadata_path)
    return metadata_path
