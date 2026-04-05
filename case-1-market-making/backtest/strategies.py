from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

from .core import MarketSnapshot, NewsEvent, OrderIntent, Portfolio, ResolutionEvent, clip


@dataclass(slots=True)
class RatesNewsMicroBacktestConfig:
    order_size: int = 1
    max_units: int = 1

    signal_window_seconds: float = 2.0
    signal_strength_per_extra_unit: float = 2.0
    min_signal_replace_seconds: float = 0.15

    cpi_min_surprise: float = 0.0002
    cpi_strength_scale: float = 3000.0
    fedspeak_min_abs_score: float = 1.0

    min_hold_seconds: float = 0.40
    base_hold_seconds: float = 0.90
    hold_seconds_per_entry_strength: float = 0.25
    hold_strength_cap: float = 6.0
    max_hold_seconds: float = 2.50
    adverse_move_ticks: float = 8.0
    take_profit_ticks: float = 14.0

    max_hike_spread: int = 14
    max_cut_spread: int = 14
    max_component_age_seconds: float = 1.00
    min_trade_cooldown_seconds: float = 0.50

    resolution_flatten: bool = True
    resolution_cooldown_seconds: float = 60.0


class RatesNewsMicroBacktestAdapter:
    """
    Backtest adapter mirroring strategies/rates_news_micro_bot.py decision logic.
    """

    SYMBOL_HIKE = "R_HIKE"
    SYMBOL_CUT = "R_CUT"

    def __init__(self, config: Optional[RatesNewsMicroBacktestConfig] = None) -> None:
        self.config = config or RatesNewsMicroBacktestConfig()
        self.leg_symbols = (self.SYMBOL_HIKE, self.SYMBOL_CUT)

        self.signal_set_at: float = float("-inf")
        self.signal_direction: int = 0
        self.signal_strength: float = 0.0
        self.signal_source: str = ""
        self.signal_metadata: dict[str, float | str] = {}

        self.suspend_until: float = float("-inf")
        self.market_resolved_at: float = float("-inf")

        self.pair_opened_at: Optional[float] = None
        self.pair_entry_tilt: Optional[float] = None
        self.pair_entry_strength: Optional[float] = None
        self.pair_entry_source: Optional[str] = None

        self._last_entry_at: dict[str, float] = {
            self.SYMBOL_HIKE: float("-inf"),
            self.SYMBOL_CUT: float("-inf"),
        }

    def _fedspeak_score(self, text: str) -> float:
        s = text.lower()
        hawkish = (
            "sticky prices",
            "strong demand",
            "inflation",
            "higher for longer",
            "overheating",
            "pressure on the fed",
            "restrictive for longer",
            "wage growth",
        )
        dovish = (
            "balanced risks",
            "slowdown",
            "softer demand",
            "disinflation",
            "downside risks",
            "easing",
            "cooling labor",
            "moving back to target",
        )
        score = 0.0
        for token in hawkish:
            if token in s:
                score += 1.0
        for token in dovish:
            if token in s:
                score -= 1.0
        return score

    def _pair_state(self, snapshot: MarketSnapshot) -> Optional[dict[str, float]]:
        hike = snapshot.quote(self.SYMBOL_HIKE)
        cut = snapshot.quote(self.SYMBOL_CUT)
        if None in (hike.bid, hike.ask, hike.mid, cut.bid, cut.ask, cut.mid):
            return None
        if hike.ask <= hike.bid or cut.ask <= cut.bid:
            return None
        if hike.age_seconds is None or hike.age_seconds > self.config.max_component_age_seconds:
            return None
        if cut.age_seconds is None or cut.age_seconds > self.config.max_component_age_seconds:
            return None
        return {
            "hike_mid": float(hike.mid),
            "cut_mid": float(cut.mid),
            "tilt_mid": float(hike.mid) - float(cut.mid),
            "hike_spread": float(hike.ask - hike.bid),
            "cut_spread": float(cut.ask - cut.bid),
        }

    def _quotes_ok_for_entry(self, state: dict[str, float]) -> bool:
        return (
            state["hike_spread"] <= self.config.max_hike_spread
            and state["cut_spread"] <= self.config.max_cut_spread
        )

    def _current_units_estimate(self, portfolio: Portfolio) -> int:
        pos_hike = int(portfolio.qty(self.SYMBOL_HIKE))
        pos_cut = int(portfolio.qty(self.SYMBOL_CUT))
        u_hike = pos_hike
        u_cut = -pos_cut
        if u_hike == u_cut:
            return int(u_hike)
        return int(round((u_hike + u_cut) / 2.0))

    def _has_inventory(self, portfolio: Portfolio) -> bool:
        return any(int(portfolio.qty(s)) != 0 for s in self.leg_symbols)

    def _leg_targets_from_units(self, units: int) -> dict[str, int]:
        return {
            self.SYMBOL_HIKE: units,
            self.SYMBOL_CUT: -units,
        }

    def _set_signal(
        self,
        *,
        direction: int,
        strength: float,
        source: str,
        now: float,
        metadata: dict[str, float | str],
    ) -> None:
        if direction == 0 or strength <= 0.0:
            return
        if now - self.signal_set_at < self.config.min_signal_replace_seconds and direction == self.signal_direction:
            return
        self.signal_set_at = now
        self.signal_direction = 1 if direction > 0 else -1
        self.signal_strength = float(strength)
        self.signal_source = source
        self.signal_metadata = dict(metadata)

    def _active_signal(self, now: float) -> Optional[dict[str, float | int | str]]:
        if now >= self.suspend_until:
            age = now - self.signal_set_at
            if self.signal_direction != 0 and age <= self.config.signal_window_seconds:
                return {
                    "direction": self.signal_direction,
                    "strength": self.signal_strength,
                    "source": self.signal_source,
                    "age_seconds": age,
                    **self.signal_metadata,
                }
        return None

    def _target_units_from_signal(self, signal: dict[str, float | int | str]) -> int:
        direction = int(signal["direction"])
        strength = abs(float(signal["strength"]))
        units = 1
        if self.config.max_units > 1 and self.config.signal_strength_per_extra_unit > 0.0:
            units += int(max(0.0, strength - 1.0) // self.config.signal_strength_per_extra_unit)
        units = min(self.config.max_units, units)
        return units if direction > 0 else -units

    def _position_hold_limit(self) -> float:
        if self.pair_entry_strength is None:
            return self.config.max_hold_seconds
        s = min(abs(self.pair_entry_strength), self.config.hold_strength_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_strength * s
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _pair_move_proxy(self, current_tilt: float, units: int) -> Optional[float]:
        if units == 0 or self.pair_entry_tilt is None:
            return None
        sign = 1.0 if units > 0 else -1.0
        return sign * (current_tilt - self.pair_entry_tilt)

    def _sync_pair_entry_state(
        self,
        *,
        now: float,
        state: Optional[dict[str, float]],
        active_signal: Optional[dict[str, float | int | str]],
        portfolio: Portfolio,
    ) -> None:
        units = self._current_units_estimate(portfolio)
        if units != 0:
            if self.pair_opened_at is None:
                self.pair_opened_at = now
                if state is not None:
                    self.pair_entry_tilt = float(state["tilt_mid"])
                if active_signal is not None:
                    self.pair_entry_strength = abs(float(active_signal["strength"]))
                    self.pair_entry_source = str(active_signal["source"])
            elif self.pair_entry_tilt is None and state is not None:
                self.pair_entry_tilt = float(state["tilt_mid"])
        else:
            self.pair_opened_at = None
            self.pair_entry_tilt = None
            self.pair_entry_strength = None
            self.pair_entry_source = None

    def _base_metadata(
        self,
        state: Optional[dict[str, float]],
        units: int,
        signal: Optional[dict[str, float | int | str]],
        signal_units: int,
    ) -> dict[str, float | int | str]:
        meta: dict[str, float | int | str] = {
            "units": units,
            "signal_units": signal_units,
        }
        if state is not None:
            meta.update(
                {
                    "tilt_mid": float(state["tilt_mid"]),
                    "hike_mid": float(state["hike_mid"]),
                    "cut_mid": float(state["cut_mid"]),
                    "hike_spread": float(state["hike_spread"]),
                    "cut_spread": float(state["cut_spread"]),
                }
            )
        if signal is not None:
            meta.update(
                {
                    "signal_direction": int(signal["direction"]),
                    "signal_strength": float(signal["strength"]),
                    "signal_source": str(signal["source"]),
                    "signal_age_seconds": float(signal["age_seconds"]),
                }
            )
            for k, v in signal.items():
                if k in {"direction", "strength", "source", "age_seconds"}:
                    continue
                if isinstance(v, (int, float, str)):
                    meta[str(k)] = v
        if self.pair_entry_strength is not None:
            meta["entry_strength"] = float(self.pair_entry_strength)
        if self.pair_entry_source is not None:
            meta["entry_source"] = self.pair_entry_source
        if self.pair_entry_tilt is not None:
            meta["entry_tilt"] = float(self.pair_entry_tilt)
        return meta

    def _intent_to_target(
        self,
        *,
        symbol: str,
        current: int,
        target: int,
        reason: str,
        metadata: dict[str, float | int | str],
        now: float,
    ) -> Optional[OrderIntent]:
        if current == target:
            return None

        if target == 0:
            qty = min(abs(current), max(1, int(self.config.order_size)))
            if qty <= 0:
                return None
            side = "sell" if current > 0 else "buy"
            return OrderIntent(
                symbol=symbol,
                side=side,
                qty=qty,
                purpose="exit",
                reason=reason,
                metadata=dict(metadata),
            )

        if current == 0:
            if now - self._last_entry_at[symbol] < self.config.min_trade_cooldown_seconds:
                return None
            qty = min(abs(target), max(1, int(self.config.order_size)))
            if qty <= 0:
                return None
            side = "buy" if target > 0 else "sell"
            self._last_entry_at[symbol] = now
            return OrderIntent(
                symbol=symbol,
                side=side,
                qty=qty,
                purpose="entry",
                reason=reason,
                metadata=dict(metadata),
            )

        if current * target > 0:
            if abs(target) > abs(current):
                if now - self._last_entry_at[symbol] < self.config.min_trade_cooldown_seconds:
                    return None
                qty = min(abs(target) - abs(current), max(1, int(self.config.order_size)))
                if qty <= 0:
                    return None
                side = "buy" if target > 0 else "sell"
                self._last_entry_at[symbol] = now
                return OrderIntent(
                    symbol=symbol,
                    side=side,
                    qty=qty,
                    purpose="entry",
                    reason=f"{reason}_scale_in",
                    metadata=dict(metadata),
                )

            qty = min(abs(current) - abs(target), max(1, int(self.config.order_size)))
            if qty <= 0:
                return None
            side = "sell" if current > 0 else "buy"
            return OrderIntent(
                symbol=symbol,
                side=side,
                qty=qty,
                purpose="exit",
                reason=f"{reason}_reduce",
                metadata=dict(metadata),
            )

        qty = min(abs(current), max(1, int(self.config.order_size)))
        if qty <= 0:
            return None
        side = "sell" if current > 0 else "buy"
        return OrderIntent(
            symbol=symbol,
            side=side,
            qty=qty,
            purpose="exit",
            reason=f"{reason}_flip",
            metadata=dict(metadata),
        )

    def _plan_target_units(
        self,
        *,
        now: float,
        state: Optional[dict[str, float]],
        signal: Optional[dict[str, float | int | str]],
        portfolio: Portfolio,
    ) -> tuple[int, str, dict[str, float | int | str]]:
        units = self._current_units_estimate(portfolio)
        hold_time = None if self.pair_opened_at is None else now - self.pair_opened_at
        hold_limit = self._position_hold_limit()

        signal_units = 0
        if signal is not None and state is not None and self._quotes_ok_for_entry(state):
            signal_units = self._target_units_from_signal(signal)

        if self._has_inventory(portfolio):
            target_units = units
            reason = "hold"

            if self.market_resolved_at > float("-inf") and self.config.resolution_flatten:
                target_units = 0
                reason = "market_resolved"
            elif signal is not None and signal_units != 0 and signal_units * units < 0:
                target_units = 0
                reason = "signal_flip"
            elif signal is not None and signal_units != 0 and signal_units * units > 0 and abs(signal_units) > abs(units):
                target_units = signal_units
                reason = "signal_scale_in"

            move = None if state is None else self._pair_move_proxy(float(state["tilt_mid"]), units)
            if (
                target_units != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move <= -self.config.adverse_move_ticks
            ):
                target_units = 0
                reason = f"adverse_stop move={move:.2f}"
            elif (
                target_units != 0
                and hold_time is not None
                and hold_time >= self.config.min_hold_seconds
                and move is not None
                and move >= self.config.take_profit_ticks
            ):
                target_units = 0
                reason = f"take_profit move={move:.2f}"
            elif target_units != 0 and hold_time is not None and hold_time >= hold_limit:
                target_units = 0
                reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"

            metadata = self._base_metadata(state, units, signal, signal_units)
            metadata["hold_limit"] = hold_limit
            metadata["has_inventory"] = 1
            if hold_time is not None:
                metadata["hold_time"] = hold_time
            if move is not None:
                metadata["move_ticks"] = move
            return target_units, reason, metadata

        if signal_units == 0:
            metadata = self._base_metadata(state, units, signal, signal_units)
            metadata["has_inventory"] = 0
            return 0, "flat_wait", metadata

        metadata = self._base_metadata(state, units, signal, signal_units)
        metadata["has_inventory"] = 0
        return signal_units, "news_tilt", metadata

    def on_news(self, news: NewsEvent) -> None:
        now = news.t
        payload = news.payload.get("news_release", news.payload)
        if not isinstance(payload, dict):
            return
        kind = str(payload.get("kind", ""))
        new_data = payload.get("new_data", {}) or {}
        if not isinstance(new_data, dict):
            return

        if kind == "structured":
            subtype = str(new_data.get("structured_subtype", ""))
            if subtype == "cpi_print":
                actual = new_data.get("actual")
                forecast = new_data.get("forecast")
                if isinstance(actual, (int, float)) and isinstance(forecast, (int, float)):
                    surprise = float(actual) - float(forecast)
                    if abs(surprise) >= self.config.cpi_min_surprise:
                        self._set_signal(
                            direction=1 if surprise > 0 else -1,
                            strength=abs(surprise) * self.config.cpi_strength_scale,
                            source="cpi_surprise",
                            now=now,
                            metadata={
                                "cpi_surprise": surprise,
                                "cpi_actual": float(actual),
                                "cpi_forecast": float(forecast),
                            },
                        )
            elif subtype == "earnings":
                # Matching live behavior: avoid entries exactly at earnings timestamps.
                self.suspend_until = max(self.suspend_until, now + 1.0)

        elif kind == "unstructured":
            news_type = str(new_data.get("type", ""))
            content = str(new_data.get("content", ""))
            if news_type == "FedSpeak":
                raw_score = self._fedspeak_score(content)
                if abs(raw_score) >= self.config.fedspeak_min_abs_score:
                    self._set_signal(
                        direction=1 if raw_score > 0 else -1,
                        strength=abs(raw_score),
                        source="fedspeak",
                        now=now,
                        metadata={
                            "fedspeak_score": float(raw_score),
                            "headline": content[:160],
                        },
                    )

    def on_resolution(self, resolution: ResolutionEvent) -> None:
        now = resolution.t
        self.market_resolved_at = now
        self.suspend_until = max(self.suspend_until, now + self.config.resolution_cooldown_seconds)

    def step(self, *, snapshot: MarketSnapshot, portfolio: Portfolio) -> list[OrderIntent]:
        now = snapshot.t
        state = self._pair_state(snapshot)
        signal = self._active_signal(now)
        self._sync_pair_entry_state(now=now, state=state, active_signal=signal, portfolio=portfolio)
        target_units, reason, metadata = self._plan_target_units(
            now=now,
            state=state,
            signal=signal,
            portfolio=portfolio,
        )
        leg_targets = self._leg_targets_from_units(target_units)
        intents: list[OrderIntent] = []
        for symbol in self.leg_symbols:
            current = int(portfolio.qty(symbol))
            intent = self._intent_to_target(
                symbol=symbol,
                current=current,
                target=leg_targets[symbol],
                reason=reason,
                metadata={**metadata, "target_units": target_units, "target_pos": leg_targets[symbol]},
                now=now,
            )
            if intent is not None:
                intents.append(intent)
        return intents


@dataclass(slots=True)
class ParityErrKBacktestConfig:
    order_size: int = 1
    max_units: int = 2
    strike: float = 1050.0
    entry_signal: str = "mid_error"  # "mid_error" | "bound_skew"
    entry_error_abs: float = 2.5
    entry_error_spread_mult: float = 0.05
    entry_error_per_extra_unit: float = 1.5
    exit_error_abs: float = 0.75
    min_hold_seconds: float = 0.5
    base_hold_seconds: float = 2.0
    hold_seconds_per_entry_error: float = 0.60
    hold_error_cap: float = 6.0
    max_hold_seconds: float = 7.0
    adverse_move_ticks: float = 1.5
    take_profit_ticks: float = 2.5
    max_b_spread: int = 8
    max_option_spread: int = 8
    max_component_age_seconds: float = 1.25
    min_trade_cooldown_seconds: float = 0.75
    news_cooldown_seconds: float = 2.0
    earnings_cooldown_seconds: float = 6.0


class ParityErrKBacktestAdapter:
    """
    Backtest adapter mirroring strategies/parity_err_k1050_bot.py.
    """

    def __init__(self, config: Optional[ParityErrKBacktestConfig] = None) -> None:
        self.config = config or ParityErrKBacktestConfig()
        strike_int = int(round(self.config.strike))
        if abs(self.config.strike - float(strike_int)) > 1e-9:
            raise ValueError(f"strike must map to an integer option symbol, got {self.config.strike}")

        self.symbol_b = "B"
        self.symbol_call = f"B_C_{strike_int}"
        self.symbol_put = f"B_P_{strike_int}"
        self.strategy_tag = f"parity_err_k{strike_int}"
        self.leg_symbols = (self.symbol_b, self.symbol_call, self.symbol_put)

        self.suspend_until: float = float("-inf")
        self.inventory_opened_at: Optional[float] = None
        self.entry_error: Optional[float] = None
        self.entry_signal_value: Optional[float] = None

        self._last_entry_at: dict[str, float] = {s: float("-inf") for s in self.leg_symbols}

    def _components_are_fresh(self, snapshot: MarketSnapshot) -> bool:
        for symbol in self.leg_symbols:
            q = snapshot.quote(symbol)
            if q.mid is None or q.age_seconds is None:
                return False
            if q.age_seconds > self.config.max_component_age_seconds:
                return False
        return True

    def _parity_state(self, snapshot: MarketSnapshot) -> Optional[dict[str, float]]:
        if not self._components_are_fresh(snapshot):
            return None

        q_b = snapshot.quote(self.symbol_b)
        q_c = snapshot.quote(self.symbol_call)
        q_p = snapshot.quote(self.symbol_put)
        if None in (q_b.bid, q_b.ask, q_b.mid, q_c.bid, q_c.ask, q_c.mid, q_p.bid, q_p.ask, q_p.mid):
            return None
        if q_b.ask <= q_b.bid or q_c.ask <= q_c.bid or q_p.ask <= q_p.bid:
            return None

        err = float(q_c.mid) - float(q_p.mid) - (float(q_b.mid) - self.config.strike)
        short_bound_gap = float(q_c.bid) - float(q_p.ask) - (float(q_b.ask) - self.config.strike)
        long_bound_gap = (float(q_b.bid) - self.config.strike) - (float(q_c.ask) - float(q_p.bid))
        bound_skew = short_bound_gap - long_bound_gap
        return {
            "error": err,
            "short_bound_gap": short_bound_gap,
            "long_bound_gap": long_bound_gap,
            "bound_skew": bound_skew,
            "b_mid": float(q_b.mid),
            "call_mid": float(q_c.mid),
            "put_mid": float(q_p.mid),
            "b_spread": float(q_b.ask - q_b.bid),
            "call_spread": float(q_c.ask - q_c.bid),
            "put_spread": float(q_p.ask - q_p.bid),
            "total_spread": float((q_b.ask - q_b.bid) + (q_c.ask - q_c.bid) + (q_p.ask - q_p.bid)),
        }

    def _positions(self, portfolio: Portfolio) -> dict[str, int]:
        return {s: int(portfolio.qty(s)) for s in self.leg_symbols}

    def _has_inventory(self, portfolio: Portfolio) -> bool:
        return any(portfolio.qty(s) != 0 for s in self.leg_symbols)

    def _current_units_estimate(self, portfolio: Portfolio) -> int:
        pos = self._positions(portfolio)
        u_b = pos[self.symbol_b]
        u_c = -pos[self.symbol_call]
        u_p = pos[self.symbol_put]
        if u_b == u_c == u_p:
            return int(u_b)
        return int(round((u_b + u_c + u_p) / 3.0))

    def _signal_value(self, state: dict[str, float]) -> float:
        if self.config.entry_signal == "bound_skew":
            return float(state["bound_skew"])
        return float(state["error"])

    def _required_entry_abs(self, state: dict[str, float]) -> float:
        return self.config.entry_error_abs + self.config.entry_error_spread_mult * float(state["total_spread"])

    def _target_units(self, signal_value: float, state: dict[str, float]) -> int:
        required_abs = self._required_entry_abs(state)
        abs_sig = abs(signal_value)
        if abs_sig < required_abs:
            return 0
        units = 1
        if self.config.max_units > 1 and self.config.entry_error_per_extra_unit > 0:
            extra = abs_sig - required_abs
            units += int(max(0.0, extra) // self.config.entry_error_per_extra_unit)
        units = min(self.config.max_units, units)
        return units if signal_value > 0 else -units

    def _leg_targets_from_units(self, units: int) -> dict[str, int]:
        return {
            self.symbol_b: units,
            self.symbol_call: -units,
            self.symbol_put: units,
        }

    def _position_hold_limit(self) -> float:
        if self.entry_error is None:
            return self.config.max_hold_seconds
        err_for_sizing = min(abs(self.entry_error), self.config.hold_error_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_error * err_for_sizing
        return max(self.config.min_hold_seconds, min(self.config.max_hold_seconds, hold_limit))

    def _signal_quality_ok_for_entry(self, state: dict[str, float]) -> bool:
        return (
            state["b_spread"] <= self.config.max_b_spread
            and state["call_spread"] <= self.config.max_option_spread
            and state["put_spread"] <= self.config.max_option_spread
        )

    def _maybe_update_inventory_timers(
        self,
        *,
        now: float,
        state: Optional[dict[str, float]],
        portfolio: Portfolio,
    ) -> None:
        has_inventory = self._has_inventory(portfolio)
        if has_inventory and self.inventory_opened_at is None:
            self.inventory_opened_at = now
            if state is not None:
                self.entry_error = float(state["error"])
                self.entry_signal_value = self._signal_value(state)
        elif not has_inventory:
            self.inventory_opened_at = None
            self.entry_error = None
            self.entry_signal_value = None

    def _signal_move_proxy(self, current_signal: float, units: int) -> Optional[float]:
        if units == 0:
            return None
        reference = self.entry_signal_value if self.entry_signal_value is not None else self.entry_error
        if reference is None:
            return None
        sign = 1.0 if units > 0 else -1.0
        return -sign * (current_signal - reference)

    def _base_metadata(
        self,
        state: Optional[dict[str, float]],
        units: int,
        signal_units: int,
    ) -> dict[str, float | int]:
        metadata: dict[str, float | int] = {
            "units": units,
            "signal_units": signal_units,
        }
        if self.entry_error is not None:
            metadata["entry_error"] = float(self.entry_error)
        if self.entry_signal_value is not None:
            metadata["entry_signal"] = float(self.entry_signal_value)
        if state is not None:
            metadata.update(
                {
                    "signal_value": self._signal_value(state),
                    "error": float(state["error"]),
                    "short_bound_gap": float(state["short_bound_gap"]),
                    "long_bound_gap": float(state["long_bound_gap"]),
                    "bound_skew": float(state["bound_skew"]),
                    "b_mid": float(state["b_mid"]),
                    "call_mid": float(state["call_mid"]),
                    "put_mid": float(state["put_mid"]),
                    "b_spread": float(state["b_spread"]),
                    "call_spread": float(state["call_spread"]),
                    "put_spread": float(state["put_spread"]),
                    "total_spread": float(state["total_spread"]),
                }
            )
        return metadata

    def _intent_to_target(
        self,
        *,
        symbol: str,
        current: int,
        target: int,
        reason: str,
        metadata: dict[str, float | int],
        now: float,
    ) -> Optional[OrderIntent]:
        if current == target:
            return None

        if target == 0:
            qty = min(abs(current), max(1, int(self.config.order_size)))
            if qty <= 0:
                return None
            side = "sell" if current > 0 else "buy"
            return OrderIntent(
                symbol=symbol,
                side=side,
                qty=qty,
                purpose="exit",
                reason=reason,
                metadata=dict(metadata),
            )

        if current == 0:
            if now - self._last_entry_at[symbol] < self.config.min_trade_cooldown_seconds:
                return None
            qty = min(abs(target), max(1, int(self.config.order_size)))
            if qty <= 0:
                return None
            side = "buy" if target > 0 else "sell"
            self._last_entry_at[symbol] = now
            return OrderIntent(
                symbol=symbol,
                side=side,
                qty=qty,
                purpose="entry",
                reason=reason,
                metadata=dict(metadata),
            )

        if current * target > 0:
            if abs(target) > abs(current):
                if now - self._last_entry_at[symbol] < self.config.min_trade_cooldown_seconds:
                    return None
                qty = min(abs(target) - abs(current), max(1, int(self.config.order_size)))
                if qty <= 0:
                    return None
                side = "buy" if target > 0 else "sell"
                self._last_entry_at[symbol] = now
                return OrderIntent(
                    symbol=symbol,
                    side=side,
                    qty=qty,
                    purpose="entry",
                    reason=f"{reason}_scale_in",
                    metadata=dict(metadata),
                )

            qty = min(abs(current) - abs(target), max(1, int(self.config.order_size)))
            if qty <= 0:
                return None
            side = "sell" if current > 0 else "buy"
            return OrderIntent(
                symbol=symbol,
                side=side,
                qty=qty,
                purpose="exit",
                reason=f"{reason}_reduce",
                metadata=dict(metadata),
            )

        qty = min(abs(current), max(1, int(self.config.order_size)))
        if qty <= 0:
            return None
        side = "sell" if current > 0 else "buy"
        return OrderIntent(
            symbol=symbol,
            side=side,
            qty=qty,
            purpose="exit",
            reason=f"{reason}_flip",
            metadata=dict(metadata),
        )

    def _plan_target_units(
        self,
        *,
        now: float,
        state: Optional[dict[str, float]],
        portfolio: Portfolio,
    ) -> tuple[int, str, dict[str, float | int]]:
        units = self._current_units_estimate(portfolio)
        hold_time = None if self.inventory_opened_at is None else now - self.inventory_opened_at
        hold_limit = self._position_hold_limit()

        signal_units = 0
        signal_value = None
        required_entry_abs = None
        if state is not None:
            signal_value = self._signal_value(state)
            required_entry_abs = self._required_entry_abs(state)
            signal_units = self._target_units(signal_value, state)

        if self._has_inventory(portfolio):
            reason = "hold"
            if state is not None and abs(float(state["error"])) <= self.config.exit_error_abs:
                reason = "parity_closed"
                target_units = 0
            else:
                target_units = units
                move = None if state is None or signal_value is None else self._signal_move_proxy(signal_value, units)
                if (
                    hold_time is not None
                    and hold_time >= self.config.min_hold_seconds
                    and move is not None
                    and move <= -self.config.adverse_move_ticks
                ):
                    reason = f"adverse_stop move={move:.2f}"
                    target_units = 0
                elif (
                    hold_time is not None
                    and hold_time >= self.config.min_hold_seconds
                    and move is not None
                    and move >= self.config.take_profit_ticks
                ):
                    reason = f"take_profit move={move:.2f}"
                    target_units = 0
                elif hold_time is not None and hold_time >= hold_limit:
                    reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"
                    target_units = 0
                elif signal_units != 0 and signal_units * units > 0 and abs(signal_units) > abs(units):
                    reason = "parity_scale_in"
                    target_units = signal_units

            metadata = self._base_metadata(state, units, signal_units)
            metadata["hold_limit"] = hold_limit
            if hold_time is not None:
                metadata["hold_time"] = hold_time
            if required_entry_abs is not None:
                metadata["required_entry_abs"] = required_entry_abs
            metadata["has_inventory"] = 1
            return target_units, reason, metadata

        if now < self.suspend_until or state is None or not self._signal_quality_ok_for_entry(state):
            metadata = self._base_metadata(state, units, signal_units)
            if required_entry_abs is not None:
                metadata["required_entry_abs"] = required_entry_abs
            metadata["has_inventory"] = 0
            return 0, "flat_wait", metadata

        metadata = self._base_metadata(state, units, signal_units)
        if required_entry_abs is not None:
            metadata["required_entry_abs"] = required_entry_abs
        metadata["has_inventory"] = 0
        return signal_units, self.strategy_tag, metadata

    def on_news(self, news: NewsEvent) -> None:
        now = news.t
        payload = news.payload.get("news_release", news.payload)
        if not isinstance(payload, dict):
            return
        cooldown = self.config.news_cooldown_seconds
        if payload.get("kind") == "structured":
            new_data = payload.get("new_data", {}) or {}
            if isinstance(new_data, dict) and new_data.get("structured_subtype") == "earnings":
                cooldown = max(cooldown, self.config.earnings_cooldown_seconds)
        self.suspend_until = max(self.suspend_until, now + cooldown)

    def on_resolution(self, resolution: ResolutionEvent) -> None:
        _ = resolution

    def step(self, *, snapshot: MarketSnapshot, portfolio: Portfolio) -> list[OrderIntent]:
        now = snapshot.t
        state = self._parity_state(snapshot)
        had_inventory = self._has_inventory(portfolio)
        self._maybe_update_inventory_timers(now=now, state=state, portfolio=portfolio)
        target_units, reason, metadata = self._plan_target_units(now=now, state=state, portfolio=portfolio)
        leg_targets = self._leg_targets_from_units(target_units)
        positions = self._positions(portfolio)

        intents: list[OrderIntent] = []
        for symbol in self.leg_symbols:
            intent = self._intent_to_target(
                symbol=symbol,
                current=positions[symbol],
                target=leg_targets[symbol],
                reason=reason,
                metadata={**metadata, "target_units": target_units, "target_pos": leg_targets[symbol]},
                now=now,
            )
            if intent is not None:
                intents.append(intent)

        # Align with live behavior where entry references are set at open.
        if not had_inventory and target_units != 0 and state is not None:
            self.inventory_opened_at = now
            self.entry_error = float(state["error"])
            self.entry_signal_value = self._signal_value(state)

        return intents


@dataclass(slots=True)
class RatesLedCBacktestConfig:
    order_size: int = 1
    max_position: int = 1
    shock_lookback_seconds: float = 2.0
    news_window_seconds: float = 4.0
    earnings_cooldown_seconds: float = 6.0
    min_rate_change_with_news_bps: float = 0.5
    min_rate_change_without_news_bps: float = 1.25
    c_beta_per_rate_bps: float = -3.3
    entry_lag_with_news: float = 6.0
    entry_lag_without_news: float = 10.0
    entry_lag_per_extra_unit: float = 4.0
    exit_lag_abs: float = 2.5
    min_hold_seconds: float = 0.75
    base_hold_seconds: float = 2.0
    hold_seconds_per_entry_lag: float = 0.35
    hold_lag_cap: float = 20.0
    max_hold_seconds: float = 6.0
    adverse_move_ticks: float = 4.0
    take_profit_ticks: float = 10.0
    min_trade_cooldown_seconds: float = 1.5
    max_c_spread: int = 14


class RatesLedCBacktestAdapter:
    """
    Backtest adapter mirroring strategies/rates_led_c_bot.py.
    """

    def __init__(self, config: Optional[RatesLedCBacktestConfig] = None) -> None:
        self.config = config or RatesLedCBacktestConfig()
        self.state_history: deque[tuple[float, float, float]] = deque(maxlen=5000)
        self.last_macro_news_time: float = float("-inf")
        self.suspend_until: float = float("-inf")
        self._last_entry_at: float = float("-inf")

    def _rate_state_bps(self, snapshot: MarketSnapshot) -> Optional[float]:
        cut = snapshot.quote("R_CUT").mid
        hike = snapshot.quote("R_HIKE").mid
        if cut is None or hike is None:
            return None
        return 25.0 * ((float(hike) - float(cut)) / 1000.0)

    def _c_best_prices(self, snapshot: MarketSnapshot) -> tuple[Optional[float], Optional[float], Optional[float]]:
        q = snapshot.quote("C")
        return q.bid, q.ask, q.mid

    def _append_state_sample(self, snapshot: MarketSnapshot) -> None:
        rate_bps = self._rate_state_bps(snapshot)
        _bid, _ask, c_mid = self._c_best_prices(snapshot)
        if rate_bps is None or c_mid is None:
            return
        now = snapshot.t
        if self.state_history and now - self.state_history[-1][0] < 0.05:
            self.state_history[-1] = (now, rate_bps, float(c_mid))
        else:
            self.state_history.append((now, rate_bps, float(c_mid)))

    def _state_at_or_before(self, target_t: float) -> Optional[tuple[float, float, float]]:
        for sample in reversed(self.state_history):
            if sample[0] <= target_t:
                return sample
        return None

    def _current_signal(self, snapshot: MarketSnapshot) -> Optional[dict[str, float | str]]:
        now = snapshot.t
        current_rate = self._rate_state_bps(snapshot)
        bid, ask, c_mid = self._c_best_prices(snapshot)
        if current_rate is None or c_mid is None or bid is None or ask is None:
            return None
        if ask <= bid or (ask - bid) > self.config.max_c_spread:
            return None

        anchor = self._state_at_or_before(now - self.config.shock_lookback_seconds)
        if anchor is None:
            return None
        _t0, rate0, c0 = anchor
        rate_change = current_rate - rate0
        c_change = float(c_mid) - c0
        predicted_c_change = self.config.c_beta_per_rate_bps * rate_change
        lag = predicted_c_change - c_change
        recent_macro_news = (now - self.last_macro_news_time) <= self.config.news_window_seconds
        min_rate_change = (
            self.config.min_rate_change_with_news_bps
            if recent_macro_news
            else self.config.min_rate_change_without_news_bps
        )
        entry_lag = self.config.entry_lag_with_news if recent_macro_news else self.config.entry_lag_without_news

        if abs(rate_change) < min_rate_change:
            return None
        if lag >= entry_lag:
            return {
                "side": "buy",
                "rate_change": rate_change,
                "c_change": c_change,
                "predicted_c_change": predicted_c_change,
                "lag": lag,
                "recent_macro_news": float(recent_macro_news),
                "c_mid": float(c_mid),
            }
        if lag <= -entry_lag:
            return {
                "side": "sell",
                "rate_change": rate_change,
                "c_change": c_change,
                "predicted_c_change": predicted_c_change,
                "lag": lag,
                "recent_macro_news": float(recent_macro_news),
                "c_mid": float(c_mid),
            }
        return None

    def _position_hold_limit(self, portfolio: Portfolio) -> float:
        entry_lag = portfolio.position("C").entry_signal
        if entry_lag is None:
            return self.config.max_hold_seconds
        lag_for_sizing = min(abs(float(entry_lag)), self.config.hold_lag_cap)
        hold_limit = self.config.base_hold_seconds + self.config.hold_seconds_per_entry_lag * lag_for_sizing
        return float(clip(hold_limit, self.config.min_hold_seconds, self.config.max_hold_seconds))

    def _signal_target_position(self, signal: dict[str, float | str]) -> int:
        if signal["side"] not in {"buy", "sell"}:
            return 0
        recent_macro_news = bool(signal.get("recent_macro_news", 0.0))
        entry_lag = self.config.entry_lag_with_news if recent_macro_news else self.config.entry_lag_without_news
        extra_step = self.config.entry_lag_per_extra_unit
        lag_abs = abs(float(signal["lag"]))
        target_abs = 1
        if self.config.max_position > 1 and extra_step > 0:
            target_abs += int(max(0.0, lag_abs - entry_lag) // extra_step)
        target_abs = min(self.config.max_position, target_abs)
        return target_abs if signal["side"] == "buy" else -target_abs

    def on_news(self, news: NewsEvent) -> None:
        now = news.t
        payload = news.payload.get("news_release", news.payload)
        if not isinstance(payload, dict):
            return
        if payload.get("kind") == "structured":
            new_data = payload.get("new_data", {}) or {}
            if not isinstance(new_data, dict):
                return
            subtype = new_data.get("structured_subtype")
            if subtype == "cpi_print":
                self.last_macro_news_time = now
            elif subtype == "earnings":
                self.suspend_until = max(self.suspend_until, now + self.config.earnings_cooldown_seconds)
        else:
            new_data = payload.get("new_data", {}) or {}
            if not isinstance(new_data, dict):
                return
            msg_type = new_data.get("type")
            content = str(new_data.get("content") or "").lower()
            if msg_type == "FedSpeak" or "fed" in content:
                self.last_macro_news_time = now

    def on_resolution(self, resolution: ResolutionEvent) -> None:
        _ = resolution

    def step(self, *, snapshot: MarketSnapshot, portfolio: Portfolio) -> list[OrderIntent]:
        self._append_state_sample(snapshot)
        now = snapshot.t
        position = int(portfolio.qty("C"))
        signal = self._current_signal(snapshot)
        hold_time = portfolio.hold_time("C", now)

        _bid, _ask, c_mid = self._c_best_prices(snapshot)
        qty_abs = max(1, abs(position))
        raw_unrealized = portfolio.unrealized_ticks("C", c_mid)
        raw_post_move = portfolio.post_entry_move_ticks("C", c_mid)
        net_unrealized_ticks = None if raw_unrealized is None else float(raw_unrealized) / qty_abs
        post_entry_move_ticks = None if raw_post_move is None else float(raw_post_move) / qty_abs
        hold_limit = self._position_hold_limit(portfolio)

        target_position = 0
        if now >= self.suspend_until and signal is not None:
            target_position = self._signal_target_position(signal)

        if position == 0:
            if target_position == 0:
                return []
            if now - self._last_entry_at < self.config.min_trade_cooldown_seconds:
                return []
            target_qty = abs(target_position)
            metadata = dict(signal)
            metadata["target_position"] = target_position
            metadata["target_qty"] = target_qty
            side = "buy" if signal["side"] == "buy" else "sell"
            self._last_entry_at = now
            return [
                OrderIntent(
                    symbol="C",
                    side=side,
                    qty=target_qty,
                    purpose="entry",
                    reason="rates_lag",
                    metadata=metadata,
                )
            ]

        should_exit = False
        reason = ""
        lag_value = 0.0
        meta: dict[str, float | str] = {
            "hold_time": -1.0 if hold_time is None else hold_time,
            "hold_limit": hold_limit,
        }
        if net_unrealized_ticks is not None:
            meta["net_unrealized_ticks"] = net_unrealized_ticks
        if post_entry_move_ticks is not None:
            meta["post_entry_move_ticks"] = post_entry_move_ticks
        if signal is not None:
            lag_value = float(signal["lag"])
            meta.update(dict(signal))
            if position > 0 and lag_value <= self.config.exit_lag_abs:
                should_exit = True
                reason = f"lag_closed lag={lag_value:.2f}"
            elif position < 0 and lag_value >= -self.config.exit_lag_abs:
                should_exit = True
                reason = f"lag_closed lag={lag_value:.2f}"

        if (
            not should_exit
            and hold_time is not None
            and hold_time >= self.config.min_hold_seconds
            and post_entry_move_ticks is not None
            and post_entry_move_ticks <= -self.config.adverse_move_ticks
        ):
            should_exit = True
            reason = f"adverse_stop move={post_entry_move_ticks:.2f}"
        if (
            not should_exit
            and hold_time is not None
            and hold_time >= self.config.min_hold_seconds
            and net_unrealized_ticks is not None
            and net_unrealized_ticks >= self.config.take_profit_ticks
        ):
            should_exit = True
            reason = f"take_profit net={net_unrealized_ticks:.2f}"
        if not should_exit and hold_time is not None and hold_time >= hold_limit:
            should_exit = True
            reason = f"time_stop hold={hold_time:.2f} limit={hold_limit:.2f}"

        if not should_exit:
            if target_position != 0 and position * target_position > 0 and abs(target_position) > abs(position):
                if now - self._last_entry_at < self.config.min_trade_cooldown_seconds:
                    return []
                add_qty = abs(target_position) - abs(position)
                metadata = dict(signal) if signal is not None else {}
                metadata["target_position"] = target_position
                metadata["target_qty"] = add_qty
                self._last_entry_at = now
                return [
                    OrderIntent(
                        symbol="C",
                        side="buy" if target_position > 0 else "sell",
                        qty=add_qty,
                        purpose="entry",
                        reason="rates_lag_scale_in",
                        metadata=metadata,
                    )
                ]
            return []

        meta["lag"] = lag_value
        return [
            OrderIntent(
                symbol="C",
                side="sell" if position > 0 else "buy",
                qty=abs(position),
                purpose="exit",
                reason=reason,
                metadata=meta,
            )
        ]
