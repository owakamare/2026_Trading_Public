from __future__ import annotations

import ast
import json
import re
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo


LOCAL_TZ = ZoneInfo("America/Chicago")

LOG_LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"(?P<level>[A-Z]+) (?P<logger>[\w_]+) \| (?P<message>.*)$"
)

SUBMIT_RE = re.compile(
    r"^submit order_id=(?P<order_id>\S+) "
    r"purpose=(?P<purpose>\S+) "
    r"reason=(?P<reason>.*?) "
    r"side=(?P<side>\w+) "
    r"px=(?P<px>\S+) "
    r"qty=(?P<qty>\d+) "
    r"(?P<position_key>[a-z0-9_]+_pos)=(?P<position>-?\d+) "
    r"metadata=(?P<metadata>.*)$"
)

FILL_RE = re.compile(
    r"^fill order_id=(?P<order_id>\S+) "
    r"purpose=(?P<purpose>\S+) "
    r"reason=(?P<reason>.*?) "
    r"qty=(?P<qty>\d+) "
    r"px=(?P<px>\S+) "
    r"(?P<position_key>[a-z0-9_]+_pos)=(?P<position>-?\d+) "
    r"cash=(?P<cash>-?\d+(?:\.\d+)?) "
    r"pnl=(?P<pnl>-?\d+(?:\.\d+)?) "
    r"(?:realized_delta=(?P<realized_delta>-?\d+(?:\.\d+)?) "
    r"realized_total=(?P<realized_total>-?\d+(?:\.\d+)?) )?"
    r"open_orders=(?P<open_orders>\d+)$"
)

CANCEL_RE = re.compile(r"^cancel_response order_id=(?P<order_id>\S+) success=(?P<success>\S+) error=(?P<error>.*)$")
REJECT_RE = re.compile(r"^order_rejected order_id=(?P<order_id>\S+) reason=(?P<reason>.*)$")
STATUS_PNL_RE = re.compile(r"\bpnl=(-?\d+(?:\.\d+)?)\b")
STATUS_BOT_PNL_RE = re.compile(r"\bbot_pnl=(-?\d+(?:\.\d+)?)\b")
STATUS_BOT_REALIZED_RE = re.compile(r"\bbot_realized=(-?\d+(?:\.\d+)?)\b")
STATUS_CASH_RE = re.compile(r"\bcash=(-?\d+(?:\.\d+)?)\b")
STATUS_OPEN_ORDERS_RE = re.compile(r"\bopen_orders=(\d+)\b")
STATUS_ACTION_RE = re.compile(r"\baction=(.+?) open_orders=(\d+)$")
POSITION_FIELD_RE = re.compile(r"\b([a-z0-9_]+_pos|units)=(-?\d+)\b", re.IGNORECASE)


@dataclass(slots=True)
class ParsedLogLine:
    timestamp: datetime
    level: str
    logger: str
    message: str


@dataclass(slots=True)
class OpenLot:
    run_id: str
    bot_name: str
    bot_family: Optional[str]
    symbol: str
    side: str
    qty_remaining: int
    entry_time: datetime
    entry_order_id: str
    entry_reason: str
    entry_purpose: str
    entry_px: float
    entry_order_style: Optional[str]
    entry_signal_key: Optional[str]
    entry_signal_value: Optional[float]
    entry_metadata: dict[str, Any]


def parse_strategy_timestamp(raw: str) -> datetime:
    return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=LOCAL_TZ)


def json_dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def safe_literal_eval(raw: str) -> Any:
    try:
        return ast.literal_eval(raw)
    except (SyntaxError, ValueError):
        return raw


def parse_log_line(line: str) -> Optional[ParsedLogLine]:
    match = LOG_LINE_RE.match(line.rstrip("\n"))
    if not match:
        return None
    return ParsedLogLine(
        timestamp=parse_strategy_timestamp(match.group("timestamp")),
        level=match.group("level"),
        logger=match.group("logger"),
        message=match.group("message"),
    )


def normalize_symbol_from_position_key(position_key: str) -> str:
    assert position_key.endswith("_pos")
    return position_key[:-4].upper()


def extract_signal(metadata: dict[str, Any]) -> tuple[Optional[str], Optional[float]]:
    for key in ("lag", "residual", "error", "move"):
        value = metadata.get(key)
        if isinstance(value, (int, float)):
            return key, float(value)
    return None, None


def infer_bot_name(run_dir: Path, params: Optional[dict[str, Any]], loggers: set[str]) -> Optional[str]:
    if params:
        argv = params.get("argv") or []
        if argv:
            return Path(argv[0]).stem
    if loggers:
        return sorted(loggers)[0]
    name = run_dir.name
    for marker in ("-live-", "-dryrun-", "-smoketest-", "-fix-smoketest-"):
        if marker in name:
            return name.split(marker, 1)[0]
    return name


def canonical_bot_family(bot_name: Optional[str]) -> Optional[str]:
    if bot_name is None:
        return None
    family = bot_name.strip().lower().replace("-", "_")
    if family.endswith("_bot"):
        family = family[:-4]
    return family


def extract_position_ceiling(args: dict[str, Any]) -> Optional[int]:
    for key in ("max_position", "max_units"):
        value = args.get(key)
        if isinstance(value, int):
            return value
    return None


def scan_events_file(path: Path) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    symbols: set[str] = set()
    first_time: Optional[datetime] = None
    last_time: Optional[datetime] = None
    total = 0
    strategy_trade_closes: list[dict[str, Any]] = []

    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            total += 1
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                counts["__invalid_json__"] += 1
                continue
            event_name = str(payload.get("event", "unknown"))
            counts[event_name] += 1
            symbol = payload.get("symbol")
            if isinstance(symbol, str):
                symbols.add(symbol)
            wall_time_raw = payload.get("wall_time")
            if isinstance(wall_time_raw, str):
                try:
                    wall_time = datetime.fromisoformat(wall_time_raw)
                except ValueError:
                    wall_time = None
                if wall_time is not None:
                    first_time = wall_time if first_time is None else min(first_time, wall_time)
                    last_time = wall_time if last_time is None else max(last_time, wall_time)
                    if event_name == "strategy_trade_closed":
                        strategy_trade_closes.append(
                            {
                                "timestamp": wall_time,
                                "symbol": payload.get("symbol"),
                                "order_id": payload.get("order_id"),
                                "purpose": payload.get("purpose"),
                                "reason": payload.get("reason"),
                                "realized_ticks": payload.get("realized_ticks"),
                                "hold_seconds": payload.get("hold_seconds"),
                                "closed_trade_count": payload.get("closed_trade_count"),
                                "cumulative_realized_ticks": payload.get("cumulative_realized_ticks"),
                            }
                        )

    return {
        "n_event_lines": total,
        "event_counts": counts,
        "symbols_seen": sorted(symbols),
        "event_start_time": first_time,
        "event_end_time": last_time,
        "strategy_trade_closes": strategy_trade_closes,
    }


def _parse_submit(parsed: ParsedLogLine) -> Optional[dict[str, Any]]:
    match = SUBMIT_RE.match(parsed.message)
    if not match:
        return None
    metadata = safe_literal_eval(match.group("metadata"))
    if not isinstance(metadata, dict):
        metadata = {"raw_metadata": metadata}
    signal_key, signal_value = extract_signal(metadata)
    return {
        "timestamp": parsed.timestamp,
        "logger": parsed.logger,
        "order_id": match.group("order_id"),
        "purpose": match.group("purpose"),
        "reason": match.group("reason"),
        "side": match.group("side"),
        "submitted_px_raw": match.group("px"),
        "submitted_px": None if match.group("px") == "MKT" else float(match.group("px")),
        "qty": int(match.group("qty")),
        "position_before_submit": int(match.group("position")),
        "position_key": match.group("position_key"),
        "symbol": normalize_symbol_from_position_key(match.group("position_key")),
        "metadata": metadata,
        "order_style": metadata.get("order_style"),
        "entry_mid_px": metadata.get("entry_mid_px"),
        "signal_key": signal_key,
        "signal_value": signal_value,
    }


def _parse_fill(parsed: ParsedLogLine) -> Optional[dict[str, Any]]:
    match = FILL_RE.match(parsed.message)
    if not match:
        return None
    return {
        "timestamp": parsed.timestamp,
        "logger": parsed.logger,
        "order_id": match.group("order_id"),
        "purpose": match.group("purpose"),
        "reason": match.group("reason"),
        "qty": int(match.group("qty")),
        "fill_px": float(match.group("px")),
        "position_after_fill": int(match.group("position")),
        "position_key": match.group("position_key"),
        "symbol": normalize_symbol_from_position_key(match.group("position_key")),
        "cash_after": float(match.group("cash")),
        "estimated_pnl_after": float(match.group("pnl")),
        "realized_delta": None if match.group("realized_delta") is None else float(match.group("realized_delta")),
        "realized_total": None if match.group("realized_total") is None else float(match.group("realized_total")),
        "open_orders_after": int(match.group("open_orders")),
    }


def _parse_cancel(parsed: ParsedLogLine) -> Optional[dict[str, Any]]:
    match = CANCEL_RE.match(parsed.message)
    if not match:
        return None
    error_raw = match.group("error")
    error = None if error_raw == "None" else error_raw
    return {
        "timestamp": parsed.timestamp,
        "order_id": match.group("order_id"),
        "success": match.group("success") == "True",
        "error": error,
    }


def _parse_reject(parsed: ParsedLogLine) -> Optional[dict[str, Any]]:
    match = REJECT_RE.match(parsed.message)
    if not match:
        return None
    return {
        "timestamp": parsed.timestamp,
        "order_id": match.group("order_id"),
        "reason": match.group("reason"),
    }


def _parse_status(parsed: ParsedLogLine) -> Optional[dict[str, Any]]:
    if not parsed.message.startswith("status "):
        return None
    pnl_match = STATUS_PNL_RE.search(parsed.message)
    bot_pnl_match = STATUS_BOT_PNL_RE.search(parsed.message)
    bot_realized_match = STATUS_BOT_REALIZED_RE.search(parsed.message)
    cash_match = STATUS_CASH_RE.search(parsed.message)
    open_orders_match = STATUS_OPEN_ORDERS_RE.search(parsed.message)
    if not (pnl_match and cash_match and open_orders_match):
        return None

    positions = {key: int(value) for key, value in POSITION_FIELD_RE.findall(parsed.message)}
    action = None
    action_match = STATUS_ACTION_RE.search(parsed.message)
    if action_match:
        raw_action = action_match.group(1)
        if raw_action != "None":
            parsed_action = safe_literal_eval(raw_action)
            if isinstance(parsed_action, dict):
                action = parsed_action

    return {
        "timestamp": parsed.timestamp,
        "estimated_pnl": float(pnl_match.group(1)),
        "bot_pnl": None if bot_pnl_match is None else float(bot_pnl_match.group(1)),
        "bot_realized": None if bot_realized_match is None else float(bot_realized_match.group(1)),
        "cash": float(cash_match.group(1)),
        "open_orders": int(open_orders_match.group(1)),
        "positions": positions,
        "action": action,
        "raw_message": parsed.message,
    }


def scan_strategy_log(path: Path, run_id: str, bot_name: Optional[str] = None) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    fills: list[dict[str, Any]] = []
    pathologies: list[dict[str, Any]] = []
    order_context: dict[str, dict[str, Any]] = {}
    logger_names: set[str] = set()
    log_start: Optional[datetime] = None
    log_end: Optional[datetime] = None
    last_status: Optional[dict[str, Any]] = None
    exit_wait_start: Optional[datetime] = None
    exit_wait_reason: Optional[str] = None
    exit_wait_positions: Optional[dict[str, int]] = None
    exit_wait_status_count = 0

    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            parsed = parse_log_line(raw_line)
            if parsed is None:
                continue
            logger_names.add(parsed.logger)
            counts["n_strategy_lines"] += 1
            log_start = parsed.timestamp if log_start is None else min(log_start, parsed.timestamp)
            log_end = parsed.timestamp if log_end is None else max(log_end, parsed.timestamp)

            submit = _parse_submit(parsed)
            if submit is not None:
                counts["n_submits"] += 1
                if str(submit["reason"]).endswith("scale_in"):
                    counts["n_scale_in_submits"] += 1
                submit["filled_qty"] = 0
                submit["terminal"] = False
                order_context[str(submit["order_id"])] = submit
                continue

            fill = _parse_fill(parsed)
            if fill is not None:
                counts["n_fills"] += 1
                submit_ctx = order_context.get(str(fill["order_id"]), {})
                fill.update(
                    {
                        "side": submit_ctx.get("side"),
                        "submitted_px": submit_ctx.get("submitted_px"),
                        "submitted_px_raw": submit_ctx.get("submitted_px_raw"),
                        "order_style": submit_ctx.get("order_style"),
                        "entry_mid_px": submit_ctx.get("entry_mid_px"),
                        "metadata": submit_ctx.get("metadata", {}),
                        "signal_key": submit_ctx.get("signal_key"),
                        "signal_value": submit_ctx.get("signal_value"),
                    }
                )
                fills.append(fill)
                if submit_ctx:
                    submit_ctx["filled_qty"] = int(submit_ctx.get("filled_qty", 0)) + int(fill["qty"])
                    submit_ctx["terminal"] = submit_ctx["filled_qty"] >= submit_ctx["qty"]
                reason = str(fill["reason"])
                if reason.startswith("adverse_stop"):
                    counts["n_adverse_stop_exits"] += 1
                    pathologies.append(
                        {
                            "run_id": run_id,
                            "bot_name": bot_name or parsed.logger,
                            "bot_family": canonical_bot_family(bot_name or parsed.logger),
                            "timestamp": fill["timestamp"].isoformat(),
                            "symbol": fill["symbol"],
                            "pathology_type": "adverse_stop_exit",
                            "severity": "info",
                            "order_id": fill["order_id"],
                            "reason": reason,
                            "details_json": json_dumps(
                                {
                                    "qty": fill["qty"],
                                    "fill_px": fill["fill_px"],
                                    "metadata": fill["metadata"],
                                }
                            ),
                        }
                    )
                elif reason.startswith("time_stop"):
                    counts["n_time_stop_exits"] += 1
                elif reason.startswith("take_profit"):
                    counts["n_take_profit_exits"] += 1
                continue

            cancel = _parse_cancel(parsed)
            if cancel is not None:
                counts["n_cancel_responses"] += 1
                submit_ctx = order_context.get(str(cancel["order_id"]))
                if submit_ctx is not None and cancel["success"] and int(submit_ctx.get("filled_qty", 0)) == 0:
                    counts["n_cancelled_unfilled_orders"] += 1
                    pathologies.append(
                        {
                            "run_id": run_id,
                            "bot_name": bot_name or parsed.logger,
                            "bot_family": canonical_bot_family(bot_name or parsed.logger),
                            "timestamp": cancel["timestamp"].isoformat(),
                            "symbol": submit_ctx["symbol"],
                            "pathology_type": "cancelled_unfilled_order",
                            "severity": "info",
                            "order_id": cancel["order_id"],
                            "reason": submit_ctx["reason"],
                            "details_json": json_dumps(
                                {
                                    "purpose": submit_ctx["purpose"],
                                    "side": submit_ctx["side"],
                                    "qty": submit_ctx["qty"],
                                    "submitted_px": submit_ctx["submitted_px_raw"],
                                }
                            ),
                        }
                    )
                if submit_ctx is not None:
                    submit_ctx["terminal"] = True
                if cancel["error"] and "No such order" in cancel["error"]:
                    counts["n_no_such_order_cancels"] += 1
                    pathologies.append(
                        {
                            "run_id": run_id,
                            "bot_name": bot_name or parsed.logger,
                            "bot_family": canonical_bot_family(bot_name or parsed.logger),
                            "timestamp": cancel["timestamp"].isoformat(),
                            "symbol": submit_ctx["symbol"] if submit_ctx else None,
                            "pathology_type": "no_such_order_cancel",
                            "severity": "info",
                            "order_id": cancel["order_id"],
                            "reason": cancel["error"],
                            "details_json": json_dumps({}),
                        }
                    )
                continue

            reject = _parse_reject(parsed)
            if reject is not None:
                counts["n_rejections"] += 1
                submit_ctx = order_context.get(str(reject["order_id"]))
                if submit_ctx is not None:
                    submit_ctx["terminal"] = True
                pathologies.append(
                    {
                        "run_id": run_id,
                        "bot_name": bot_name or parsed.logger,
                        "bot_family": canonical_bot_family(bot_name or parsed.logger),
                        "timestamp": reject["timestamp"].isoformat(),
                        "symbol": submit_ctx["symbol"] if submit_ctx else None,
                        "pathology_type": "order_rejected",
                        "severity": "warn",
                        "order_id": reject["order_id"],
                        "reason": reject["reason"],
                        "details_json": json_dumps({}),
                    }
                )
                continue

            status = _parse_status(parsed)
            if status is not None:
                counts["n_status_lines"] += 1
                last_status = status
                action = status["action"] or {}
                positions = status["positions"]
                has_inventory = any(value != 0 for value in positions.values())
                exit_wait = action.get("kind") == "exit" and status["open_orders"] > 0 and has_inventory
                if exit_wait:
                    if exit_wait_start is None:
                        exit_wait_start = status["timestamp"]
                        exit_wait_reason = str(action.get("reason", ""))
                        exit_wait_positions = positions
                        exit_wait_status_count = 0
                    exit_wait_status_count += 1
                elif exit_wait_start is not None:
                    duration_seconds = (status["timestamp"] - exit_wait_start).total_seconds()
                    counts["n_exit_wait_episodes"] += 1
                    pathologies.append(
                        {
                            "run_id": run_id,
                            "bot_name": bot_name or parsed.logger,
                            "bot_family": canonical_bot_family(bot_name or parsed.logger),
                            "timestamp": exit_wait_start.isoformat(),
                            "symbol": None,
                            "pathology_type": "exit_wait_episode",
                            "severity": "info",
                            "order_id": None,
                            "reason": exit_wait_reason,
                            "details_json": json_dumps(
                                {
                                    "duration_seconds": duration_seconds,
                                    "status_count": exit_wait_status_count,
                                    "positions": exit_wait_positions,
                                }
                            ),
                        }
                    )
                    exit_wait_start = None
                    exit_wait_reason = None
                    exit_wait_positions = None
                    exit_wait_status_count = 0

    if exit_wait_start is not None:
        counts["n_exit_wait_episodes"] += 1
        duration_seconds = 0.0
        if log_end is not None:
            duration_seconds = (log_end - exit_wait_start).total_seconds()
        pathologies.append(
            {
                "run_id": run_id,
                "bot_name": bot_name or (sorted(logger_names)[0] if logger_names else None),
                "bot_family": canonical_bot_family(bot_name or (sorted(logger_names)[0] if logger_names else None)),
                "timestamp": exit_wait_start.isoformat(),
                "symbol": None,
                "pathology_type": "exit_wait_episode_unresolved",
                "severity": "warn",
                "order_id": None,
                "reason": exit_wait_reason,
                "details_json": json_dumps(
                    {
                        "duration_seconds": duration_seconds,
                        "status_count": exit_wait_status_count,
                        "positions": exit_wait_positions,
                    }
                ),
            }
        )

    for order_id, submit_ctx in order_context.items():
        if not submit_ctx.get("terminal", False):
            counts["n_unresolved_orders"] += 1
            pathologies.append(
                {
                    "run_id": run_id,
                    "bot_name": bot_name or (sorted(logger_names)[0] if logger_names else None),
                    "bot_family": canonical_bot_family(bot_name or (sorted(logger_names)[0] if logger_names else None)),
                    "timestamp": submit_ctx["timestamp"].isoformat(),
                    "symbol": submit_ctx["symbol"],
                    "pathology_type": "unresolved_order_at_log_end",
                    "severity": "warn",
                    "order_id": order_id,
                    "reason": submit_ctx["reason"],
                    "details_json": json_dumps(
                        {
                            "purpose": submit_ctx["purpose"],
                            "side": submit_ctx["side"],
                            "qty": submit_ctx["qty"],
                            "filled_qty": submit_ctx["filled_qty"],
                            "submitted_px": submit_ctx["submitted_px_raw"],
                        }
                    ),
                }
            )

    return {
        "loggers": logger_names,
        "strategy_start_time": log_start,
        "strategy_end_time": log_end,
        "counts": counts,
        "fills": fills,
        "pathologies": pathologies,
        "last_status": last_status,
    }


def pair_fills_to_trades(fills: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    trades: list[dict[str, Any]] = []
    pathologies: list[dict[str, Any]] = []
    open_lots: dict[tuple[str, str], deque[OpenLot]] = {}
    last_timestamp_by_run: dict[str, datetime] = {}
    bot_name_by_run: dict[str, str] = {}

    for fill in fills:
        run_id = str(fill["run_id"])
        symbol = str(fill["symbol"])
        bot_name = str(fill.get("bot_name") or "")
        bot_family = canonical_bot_family(bot_name)
        key = (run_id, symbol)
        last_timestamp_by_run[run_id] = fill["timestamp"]
        bot_name_by_run[run_id] = bot_name

        side = fill.get("side")
        if side not in {"buy", "sell"}:
            pathologies.append(
                {
                    "run_id": run_id,
                    "bot_name": bot_name,
                    "bot_family": bot_family,
                    "timestamp": fill["timestamp"].isoformat(),
                    "symbol": symbol,
                    "pathology_type": "fill_missing_side",
                    "severity": "warn",
                    "order_id": fill.get("order_id"),
                    "reason": fill.get("reason"),
                    "details_json": json_dumps({}),
                }
            )
            continue

        book = open_lots.setdefault(key, deque())
        qty_remaining = int(fill["qty"])
        fill_side = str(side)
        fill_px = float(fill["fill_px"])
        fill_timestamp = fill["timestamp"]

        while qty_remaining > 0 and book and book[0].side != fill_side:
            lot = book[0]
            close_qty = min(qty_remaining, lot.qty_remaining)
            realized_per_unit = fill_px - lot.entry_px if lot.side == "buy" else lot.entry_px - fill_px
            exit_metadata = fill.get("metadata") if isinstance(fill.get("metadata"), dict) else {}
            exit_signal_key, exit_signal_value = extract_signal(exit_metadata)
            trades.append(
                {
                    "run_id": run_id,
                    "bot_name": bot_name,
                    "bot_family": bot_family,
                    "symbol": symbol,
                    "entry_time": lot.entry_time.isoformat(),
                    "exit_time": fill_timestamp.isoformat(),
                    "hold_seconds": (fill_timestamp - lot.entry_time).total_seconds(),
                    "entry_order_id": lot.entry_order_id,
                    "exit_order_id": fill.get("order_id"),
                    "entry_side": lot.side,
                    "qty": close_qty,
                    "entry_px": lot.entry_px,
                    "exit_px": fill_px,
                    "realized_ticks": realized_per_unit * close_qty,
                    "entry_reason": lot.entry_reason,
                    "exit_reason": fill.get("reason"),
                    "entry_purpose": lot.entry_purpose,
                    "exit_purpose": fill.get("purpose"),
                    "entry_order_style": lot.entry_order_style,
                    "exit_order_style": fill.get("order_style"),
                    "entry_signal_key": lot.entry_signal_key,
                    "entry_signal_value": lot.entry_signal_value,
                    "exit_signal_key": exit_signal_key,
                    "exit_signal_value": exit_signal_value,
                    "entry_metadata_json": json_dumps(lot.entry_metadata),
                    "exit_metadata_json": json_dumps(exit_metadata),
                }
            )
            qty_remaining -= close_qty
            lot.qty_remaining -= close_qty
            if lot.qty_remaining == 0:
                book.popleft()

        if qty_remaining > 0:
            book.append(
                OpenLot(
                    run_id=run_id,
                    bot_name=bot_name,
                    bot_family=bot_family,
                    symbol=symbol,
                    side=fill_side,
                    qty_remaining=qty_remaining,
                    entry_time=fill_timestamp,
                    entry_order_id=str(fill.get("order_id")),
                    entry_reason=str(fill.get("reason") or ""),
                    entry_purpose=str(fill.get("purpose") or ""),
                    entry_px=fill_px,
                    entry_order_style=fill.get("order_style"),
                    entry_signal_key=fill.get("signal_key"),
                    entry_signal_value=fill.get("signal_value"),
                    entry_metadata=fill.get("metadata") if isinstance(fill.get("metadata"), dict) else {},
                )
            )

    for (run_id, symbol), book in open_lots.items():
        run_end = last_timestamp_by_run.get(run_id)
        bot_name = bot_name_by_run.get(run_id, "")
        for lot in book:
            age_seconds = None
            if run_end is not None:
                age_seconds = (run_end - lot.entry_time).total_seconds()
            pathologies.append(
                {
                    "run_id": run_id,
                    "bot_name": bot_name,
                    "bot_family": canonical_bot_family(bot_name),
                    "timestamp": lot.entry_time.isoformat(),
                    "symbol": symbol,
                    "pathology_type": "inventory_open_at_end",
                    "severity": "warn",
                    "order_id": lot.entry_order_id,
                    "reason": lot.entry_reason,
                    "details_json": json_dumps(
                        {
                            "qty_remaining": lot.qty_remaining,
                            "entry_px": lot.entry_px,
                            "entry_side": lot.side,
                            "age_seconds": age_seconds,
                        }
                    ),
                }
            )

    return trades, pathologies


def summarize_run(
    run_dir: Path,
    events_stats: Optional[dict[str, Any]],
    strategy_stats: Optional[dict[str, Any]],
    run_params: Optional[dict[str, Any]],
    trade_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    args = run_params.get("args", {}) if isinstance(run_params, dict) else {}
    bot_name = infer_bot_name(
        run_dir,
        run_params,
        strategy_stats["loggers"] if strategy_stats is not None else set(),
    )
    has_strategy_log = strategy_stats is not None
    has_events = events_stats is not None
    has_run_params = run_params is not None

    if has_strategy_log:
        run_kind = "strategy"
    elif has_events:
        run_kind = "observation"
    else:
        run_kind = "other"

    start_candidates = []
    end_candidates = []
    if events_stats and events_stats["event_start_time"] is not None:
        start_candidates.append(events_stats["event_start_time"])
    if strategy_stats and strategy_stats["strategy_start_time"] is not None:
        start_candidates.append(strategy_stats["strategy_start_time"])
    if events_stats and events_stats["event_end_time"] is not None:
        end_candidates.append(events_stats["event_end_time"])
    if strategy_stats and strategy_stats["strategy_end_time"] is not None:
        end_candidates.append(strategy_stats["strategy_end_time"])

    start_time = min(start_candidates) if start_candidates else None
    end_time = max(end_candidates) if end_candidates else None
    duration_seconds = None
    if start_time is not None and end_time is not None:
        duration_seconds = (end_time - start_time).total_seconds()

    event_counts = events_stats["event_counts"] if events_stats else Counter()
    strategy_counts = strategy_stats["counts"] if strategy_stats else Counter()
    last_status = strategy_stats["last_status"] if strategy_stats else None
    attributed_trade_closes = events_stats.get("strategy_trade_closes", []) if events_stats else []

    realized_ticks_total = sum(float(row["realized_ticks"]) for row in trade_rows)
    hold_values = [float(row["hold_seconds"]) for row in trade_rows]
    attributed_realized_total = sum(
        float(row.get("realized_ticks") or 0.0)
        for row in attributed_trade_closes
    )
    attributed_hold_values = [
        float(row["hold_seconds"])
        for row in attributed_trade_closes
        if isinstance(row.get("hold_seconds"), (int, float))
    ]

    return {
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "run_kind": run_kind,
        "bot_name": bot_name,
        "bot_family": canonical_bot_family(bot_name),
        "script_name": Path(run_params["argv"][0]).name if has_run_params and run_params.get("argv") else None,
        "has_events": has_events,
        "has_strategy_log": has_strategy_log,
        "has_run_params": has_run_params,
        "dry_run": args.get("dry_run") if isinstance(args, dict) else None,
        "force_market_orders": args.get("force_market_orders") if isinstance(args, dict) else None,
        "order_size": args.get("order_size") if isinstance(args, dict) else None,
        "max_position": extract_position_ceiling(args) if isinstance(args, dict) else None,
        "start_time": start_time.isoformat() if start_time is not None else None,
        "end_time": end_time.isoformat() if end_time is not None else None,
        "duration_seconds": duration_seconds,
        "event_start_time": events_stats["event_start_time"].isoformat() if events_stats and events_stats["event_start_time"] else None,
        "event_end_time": events_stats["event_end_time"].isoformat() if events_stats and events_stats["event_end_time"] else None,
        "strategy_start_time": strategy_stats["strategy_start_time"].isoformat() if strategy_stats and strategy_stats["strategy_start_time"] else None,
        "strategy_end_time": strategy_stats["strategy_end_time"].isoformat() if strategy_stats and strategy_stats["strategy_end_time"] else None,
        "n_event_lines": events_stats["n_event_lines"] if events_stats else 0,
        "n_strategy_lines": strategy_counts.get("n_strategy_lines", 0),
        "n_events_top_of_book": event_counts.get("top_of_book", 0),
        "n_events_trade": event_counts.get("trade", 0),
        "n_events_news": event_counts.get("news", 0) + event_counts.get("news_event", 0),
        "n_events_order_fill": event_counts.get("order_fill", 0),
        "n_events_strategy_trade_closed": event_counts.get("strategy_trade_closed", 0),
        "n_events_cash_update": event_counts.get("cash_update", 0),
        "n_events_position_update": event_counts.get("position_update", 0),
        "n_status_lines": strategy_counts.get("n_status_lines", 0),
        "n_submits": strategy_counts.get("n_submits", 0),
        "n_scale_in_submits": strategy_counts.get("n_scale_in_submits", 0),
        "n_fills": strategy_counts.get("n_fills", 0),
        "n_cancel_responses": strategy_counts.get("n_cancel_responses", 0),
        "n_rejections": strategy_counts.get("n_rejections", 0),
        "n_cancelled_unfilled_orders": strategy_counts.get("n_cancelled_unfilled_orders", 0),
        "n_unresolved_orders": strategy_counts.get("n_unresolved_orders", 0),
        "n_adverse_stop_exits": strategy_counts.get("n_adverse_stop_exits", 0),
        "n_time_stop_exits": strategy_counts.get("n_time_stop_exits", 0),
        "n_take_profit_exits": strategy_counts.get("n_take_profit_exits", 0),
        "n_exit_wait_episodes": strategy_counts.get("n_exit_wait_episodes", 0),
        "trade_count": len(trade_rows),
        "realized_ticks_total": realized_ticks_total,
        "realized_ticks_avg": (realized_ticks_total / len(trade_rows)) if trade_rows else None,
        "hold_seconds_avg": (sum(hold_values) / len(hold_values)) if hold_values else None,
        "attributed_trade_count": len(attributed_trade_closes),
        "attributed_realized_ticks_total": attributed_realized_total,
        "attributed_realized_ticks_avg": (attributed_realized_total / len(attributed_trade_closes)) if attributed_trade_closes else None,
        "attributed_hold_seconds_avg": (sum(attributed_hold_values) / len(attributed_hold_values)) if attributed_hold_values else None,
        "final_status_pnl": last_status["estimated_pnl"] if last_status else None,
        "final_status_bot_pnl": last_status["bot_pnl"] if last_status else None,
        "final_status_bot_realized": last_status["bot_realized"] if last_status else None,
        "final_status_cash": last_status["cash"] if last_status else None,
        "final_status_open_orders": last_status["open_orders"] if last_status else None,
        "final_nonzero_positions": json_dumps({k: v for k, v in (last_status["positions"] if last_status else {}).items() if v != 0}),
        "final_status_raw": last_status["raw_message"] if last_status else None,
        "args_json": json_dumps(args) if isinstance(args, dict) else None,
    }


def load_run_params(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)
