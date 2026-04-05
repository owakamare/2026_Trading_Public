# Native Client Feasibility

## Short Answer

Yes, we can submit orders from Rust or C++, but the best first move is not a full rewrite.

The exchange client protocol is small:
- open a bidirectional gRPC stream to `manager.Client/Start`,
- send `AuthenticateRequest`,
- send `NewOrderRequest`, `CancelOrderRequest`, and `SwapRequest`,
- keep reading `ExchangeMessageToClient` for fills, cancels, book updates, cash updates, and positions.

That means a native sender is feasible. The bigger question is whether it is the best latency dollar right now.

## What We Found

### 1. `utcxchangelib` is thin

The local package is a lightweight Python wrapper around one gRPC stream.

- `connect()` opens `stub.Start()` and writes an auth message.
- `place_order()` builds a protobuf `NewOrderRequest` and writes it on the stream.
- `cancel_order()` builds a protobuf `CancelOrderRequest` and writes it on the stream.
- `process_message()` dispatches fills, rejects, cancels, book updates, trades, news, and position updates.

So a native client does not need to reimplement a huge exchange stack. It needs to speak the same protobuf messages on the same stream and maintain local state correctly.

### 2. The protocol surface is manageable

From the generated protobufs, the key messages are:
- `ClientMessageToExchange`: `authenticate`, `new_order`, `cancel_order`, `swap`
- `ExchangeMessageToClient`: `authenticated`, `trade`, `order_fill`, `order_rejected`, `cancel_response`, `swap_response`, `book_snapshot`, `book_update`, `position_snapshot`, `news_event`, `market_resolved`, `settlement_payout`, `cash_update`, `position_update`, `error`
- `NewOrderRequest`: `symbol`, `id`, `side`, and one of `limit` or `market`
- `BookUpdate`: `symbol`, `side`, `px`, `dq`

This is enough to build either:
- a native order sender only, or
- a full native market-data + execution client.

### 3. The current Python hot spots are mostly outside protobuf construction

On the saved run `logs/rates-led-c-live-20260403-123915/events.jsonl`:
- `154,904` total events in about `600.27s`
- about `258` events/sec
- about `247` top-of-book updates/sec
- about `82` top-of-book updates/sec for `C`, `R_CUT`, `R_HIKE`, `R_HOLD` combined, which is the path that triggers the rates strategy step

Quick local microbenchmarks:
- `json.dumps(..., sort_keys=True)` on a top-of-book record: about `6.7 us` per call
- open-file append of one JSONL event: about `40 us` per call
- `_best_level()` old sort-based logic on a 40-level dict: about `5.6 us` per call
- `_state_at_or_before()` with a 5,000-sample deque and forward scan: about `423 us` per call

That last item matters more than the protobuf/send path for this bot.

## Important Blocker

The local `utcxchangelib` install is version-skewed:
- package metadata pins `protobuf==5.29.0` and `grpcio==1.71.0`
- generated `service_pb2.py` says `Protobuf Python Version: 6.31.1`
- generated `service_pb2_grpc.py` says it expects `grpcio>=1.78.0`

So before we trust performance numbers from the live client here, we should fix the environment mismatch. A native rewrite would bypass the Python runtime mismatch, but not the need to match the wire protocol.

## Recommendation

### Best near-term path

1. Keep the strategy in Python for now.
2. Optimize the obvious Python hot spots first.
3. Only move order submission into Rust/C++ if we still believe Python-side write latency is material after those fixes.

I already landed two low-risk improvements:
- `_best_level()` now uses a single-pass min/max instead of sorting all active levels.
- `_state_at_or_before()` now scans backward from the newest sample, which matches how the bot uses a recent lookback.

### If we want a native component

The most practical architecture is a native execution sidecar:
- Python keeps signal generation.
- Rust/C++ owns the gRPC stream, order IDs, submit/cancel, and fill/cancel callbacks.
- Python talks to the sidecar over a local socket or pipe with tiny messages like `submit_limit`, `submit_market`, `cancel`, and `snapshot`.

That avoids rewriting all strategy code at once while still moving the latency-sensitive transport path out of Python.

### When a full native rewrite makes sense

A full Rust/C++ bot is worth it if:
- we want deterministic low-latency book handling too,
- we plan to run a denser quoting strategy than the current sparse rates-lag taker,
- or we find that Python event handling, logging, and state bookkeeping are dominating decision latency in live competition conditions.

For the current rates-led `C` strategy, I would not start with a full rewrite.

## What A Native Client Must Implement

- gRPC stream to `manager.Client/Start`
- protobuf message generation for auth, new orders, cancels, and swaps
- monotonically increasing client-side order IDs
- local open-order tracking
- fill/reject/cancel handling
- book snapshot + incremental book update handling
- cash/position reconciliation from authoritative exchange updates
- news parsing if the strategy depends on it

## Practical Next Step

If we want to pursue this, the right next implementation is:
- extract the protocol into a checked-in `.proto` file or equivalent schema,
- build a tiny Rust proof-of-concept that authenticates and sends one order,
- then benchmark Python submit/cancel versus native submit/cancel on the same host.

That will tell us very quickly whether native order entry is worth carrying into the competition bot.
