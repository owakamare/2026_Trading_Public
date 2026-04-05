# Case 1 Exchange Event Guide

This is the practical guide for what the Case 1 exchange gives us, what is authoritative, and what we derive locally.

## Core Rule

For account state, trust these as authoritative:
- `position_snapshot`
- `cash_update`
- `position_update`

For book state, trust these as authoritative:
- `book_snapshot`
- `book_update`

Treat these as execution or market notifications, not standalone account truth:
- `order_fill`
- `order_rejected`
- `cancel_response`
- `trade`
- `news_event`

## Raw Exchange Messages

These are the message types dispatched by `utcxchangelib`.

| Message | What it means | Authoritative? | How we use it |
|---|---|---:|---|
| `authenticated` | Login response | Yes | Confirm connection succeeded |
| `position_snapshot` | Full starting positions and cash | Yes | Initialize local account state |
| `book_snapshot` | Full order book for one symbol | Yes | Initialize local book |
| `book_update` | Incremental depth change for one symbol | Yes | Maintain live order book |
| `trade` | Public trade print: symbol, price, qty | Market event | Track recent prints and market activity |
| `order_fill` | One of our orders got filled | Execution event | Order lifecycle, fill logging |
| `order_rejected` | Our order was rejected | Execution event | Risk/logging/debugging |
| `cancel_response` | Exchange response to cancel request | Execution event | Order lifecycle |
| `swap_response` | Result of ETF swap request | Execution event | ETF/basket operations |
| `news_event` | Structured or unstructured news | Yes | Signal generation |
| `cash_update` | New cash balance | Yes | Authoritative cash state |
| `position_update` | New position for one symbol | Yes | Authoritative per-symbol inventory |
| `market_resolved` | Prediction market resolved | Yes | Resolution logic |
| `settlement_payout` | Settlement payout event | Yes | End-of-round accounting |
| `error` | Exchange-side error | Yes | Logging/debugging |
| `EOF` | Stream ended | Yes | Shutdown/reconnect |

## Structured vs Unstructured News

The client parses news into a friendlier dictionary.

Structured news includes:
- `earnings`
  - fields like `asset`, `value`
- `cpi_print`
  - fields like `forecast`, `actual`

Unstructured news includes:
- free-text `content`
- `type` such as `FedSpeak`

This parsing happens in the library before it reaches our bot callbacks.

## What We Derive Locally

The exchange does **not** directly send these:
- top-of-book summaries
- midprice
- estimated PnL
- mark source

We derive them locally in [case1_live_tools.py](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/case1_live_tools.py):
- `top_of_book`
- `mid_px`
- `estimated_pnl`
- `mark_sources`
- `orphan_*` diagnostics

So these are useful, but they are our own convenience layer, not exchange-native truth.

## What Our Wrapper Logs

Our wrapper writes simplified JSONL events such as:
- `authenticated`
- `position_snapshot`
- `top_of_book`
- `trade`
- `news`
- `cash_update`
- `position_update`
- `order_fill`
- `cancel_response`
- `order_rejected`
- `swap_response`
- `market_resolved`
- `settlement_payout`
- `orphan_order_fill`
- `orphan_cancel_response`
- `orphan_order_rejected`

These are easier to analyze than the raw protobuf stream.

## Important Distinction: `order_fill` vs Account State

A fill event tells us:
- which order got filled
- fill quantity
- fill price

But the fill event itself is **not** the thing we should trust for final account state.

For account state, prefer:
- `cash_update`
- `position_update`

This matters because the exchange can send all of these close together for the same execution.

Observed example from our logs:
1. `cash_update`
2. `position_update`
3. `order_fill`

That sequence is exactly what caused the old local double-counting bug when we also mutated positions inside our fill handler.

## Old Bug and Current Fix

Old behavior:
- authoritative `cash_update` and `position_update` arrived
- then the base fill handler incremented `self.positions` again
- then our callback logged doubled local state

Fixed behavior:
- `cash_update` and `position_update` remain authoritative
- our custom `handle_order_fill` only updates open-order bookkeeping
- then our callback logs current local state without reapplying the fill

Related files:
- [case1_live_tools.py](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/case1_live_tools.py)
- [order_fill_sequence_old_vs_fixed.svg](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/order_fill_sequence_old_vs_fixed.svg)

## Practical Rules For Strategy Code

1. Use `book_snapshot` and `book_update` to maintain market state.
2. Use `news_event` for signal generation.
3. Use `order_fill` for execution bookkeeping and logging.
4. Use `cash_update` and `position_update` for authoritative account state.
5. Treat estimated PnL as local monitoring only, not the exchange scoreboard.
6. If logs disagree with the UI, first ask whether the mismatch is:
   - local mark-to-market vs exchange mark
   - derived metric vs authoritative update
   - old order state or inherited inventory

## One-Line Mental Model

The exchange gives us:
- books
- trades
- news
- order lifecycle events
- authoritative cash/position updates

We add:
- top-of-book summaries
- midprices
- estimated PnL
- diagnostics
