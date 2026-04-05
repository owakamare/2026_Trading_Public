# Rust Sidecar Integration Plan

## Purpose

This directory now contains a first-pass Rust sidecar binary:

- binary: `sidecar`
- source: `src/bin/sidecar.rs`

The goal is to let Python strategy code keep making decisions while a separate Rust process owns:

- the exchange gRPC stream,
- authentication,
- client-side order IDs,
- submit/cancel/swap requests,
- and inbound exchange event handling.

This file describes how we would integrate that later without changing the current Python path today.

## What Exists Today

The sidecar already does the Rust-side transport work:

1. Connects to the UTC exchange using `UTC_HOST`, `UTC_USERNAME`, and `UTC_PASSWORD`.
2. Authenticates on startup.
3. Reads local JSONL commands from `stdin`.
4. Emits JSONL events on `stdout`.
5. Tracks minimal local state:
   - cash
   - positions
   - open orders
   - last exchange index
6. Cleans up its own local open orders on shutdown by sending cancel requests.

Current Python bots still use `utcxchangelib`. No Python integration has been swapped yet.

## Why This Shape

Compared with Python bindings, the sidecar approach is easier to adopt safely:

- no Python native extension packaging yet,
- no interpreter/GIL concerns,
- simpler failure isolation,
- simpler live debugging,
- and we can keep existing strategy code almost unchanged.

Conceptually:

- Python stays the brain.
- Rust becomes the hands.

## Local Protocol

The sidecar uses JSON Lines.

That means:

- one JSON object per input line on `stdin`
- one JSON object per output line on `stdout`

### Commands Python Would Send

Submit a limit order:

```json
{"type":"submit_limit","request_id":"req-1","symbol":"C","qty":1,"side":"buy","px":1000}
```

Submit a market order:

```json
{"type":"submit_market","request_id":"req-2","symbol":"C","qty":1,"side":"sell"}
```

Cancel an order:

```json
{"type":"cancel","request_id":"req-3","order_id":"1775243806763"}
```

Request a local snapshot:

```json
{"type":"snapshot","request_id":"req-4"}
```

Ping:

```json
{"type":"ping","request_id":"req-5"}
```

Shutdown:

```json
{"type":"shutdown","request_id":"req-6"}
```

### Events Python Would Receive

Startup:

```json
{"type":"sidecar_started","wall_time_ns":1775240000000000000,"host":"34.197.188.76:3333","username":"...","cancel_open_on_shutdown":true}
```

Auth success/failure:

```json
{"type":"authenticated","wall_time_ns":1775240000001000000,"index":123,"success":true}
```

Local submit acknowledgement:

```json
{"type":"submit_ack","request_id":"req-1","wall_time_ns":1775240000002000000,"order_id":"1775243806763","symbol":"C","qty":1,"side":"buy","px":1000,"is_market":false}
```

Order fill:

```json
{"type":"order_fill","wall_time_ns":1775240000003000000,"index":125,"order_id":"1775243806763","symbol":"C","side":"buy","qty":1,"px":1000,"cash":-1000,"position":1}
```

Cancel response:

```json
{"type":"cancel_response","wall_time_ns":1775240000004000000,"index":126,"order_id":"1775243806763","success":true,"error":null}
```

Snapshot:

```json
{"type":"snapshot","request_id":"req-4","wall_time_ns":1775240000005000000,"auth_success":true,"last_index":126,"positions":{"cash":-1000,"C":1},"open_orders":[]}
```

The sidecar also emits:

- `trade`
- `book_snapshot`
- `book_update`
- `order_rejected`
- `swap_sent`
- `swap_response`
- `cash_update`
- `position_update`
- `news_event`
- `market_resolved`
- `settlement_payout`
- `exchange_error`
- `sidecar_stopped`

## How Python Would Use It Later

The simplest integration is a very thin wrapper around `subprocess.Popen`.

### Suggested Python Shape

1. Start the sidecar process with host/username/password env vars.
2. Keep one background reader thread or async task that reads JSONL events from stdout.
3. Keep a synchronized queue or event bus in Python.
4. Replace direct exchange actions with writes to sidecar stdin.
5. Leave strategy logic untouched as much as possible.

### Minimal Python Wrapper Sketch

```python
import json
import subprocess
import threading
from queue import Queue


class RustSidecarClient:
    def __init__(self, binary_path: str, host: str, username: str, password: str):
        self.proc = subprocess.Popen(
            [binary_path, "--host", host, "--username", username, "--password", password],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.events = Queue()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self):
        for line in self.proc.stdout:
            self.events.put(json.loads(line))

    def _send(self, payload: dict):
        self.proc.stdin.write(json.dumps(payload) + "\\n")
        self.proc.stdin.flush()

    def submit_limit(self, request_id: str, symbol: str, qty: int, side: str, px: int):
        self._send({
            "type": "submit_limit",
            "request_id": request_id,
            "symbol": symbol,
            "qty": qty,
            "side": side,
            "px": px,
        })

    def cancel(self, request_id: str, order_id: str):
        self._send({
            "type": "cancel",
            "request_id": request_id,
            "order_id": order_id,
        })
```

That wrapper is intentionally tiny. The point is that Python would still own:

- strategy logic,
- event routing,
- signal generation,
- and risk logic.

Rust would own exchange execution.

## Repo-Specific Migration Map

When we eventually wire this in, the first integration points should be the existing execution helpers rather than the strategy logic itself.

Current order-entry wrapper methods live in [case1_live_tools.py](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/case1_live_tools.py#L312):

- `LiveNotebookSession.place_limit(...)`
- `LiveNotebookSession.place_market(...)`
- `LiveNotebookSession.cancel(...)`
- `LiveNotebookSession.cancel_all(...)`
- `LiveNotebookSession.swap(...)`

Current strategy code expects an exchange client with `place_order`, `cancel_order`, and `cancel_all_open_orders` in [case1_action_engine.py](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/case1_action_engine.py#L186).

That means the lowest-risk swap later is:

1. Leave strategy code untouched.
2. Leave market-data/event ingestion on `utcxchangelib` at first.
3. Replace only the execution methods behind those wrappers.

### Method Mapping

| Current Python call | Sidecar command | What Python should wait for |
| --- | --- | --- |
| `place_order(symbol, qty, side, px)` with `px is not None` | `submit_limit` | `submit_ack` for local order ID, then normal fill/cancel events |
| `place_order(symbol, qty, side, None)` | `submit_market` | `submit_ack`, then normal fill/reject events |
| `cancel_order(order_id)` | `cancel` | `cancel_response` |
| `place_swap_order(name, qty)` | `swap` | `swap_response` |
| `cancel_all_open_orders()` | repeated `cancel` over locally tracked order IDs | all matching `cancel_response` events or timeout |
| `snapshot()`-style health check | `snapshot` | `snapshot` |

### Important Compatibility Notes

- The sidecar already generates client-side `order_id` values and returns them in `submit_ack`, so the future Python adapter should treat that event as the sidecar equivalent of `await client.place_order(...)`.
- The strategy engine currently checks `self.client.open_orders` after submission in [case1_action_engine.py](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/case1_action_engine.py#L223). A future adapter will need to maintain a Python-side `open_orders` view sourced from sidecar events.
- The first migration should not try to replace the current book-building code or event callbacks. That keeps the change focused on submit/cancel latency.
- `cancel_all_open_orders()` is not a native sidecar command today; Python should implement it by iterating over known open order IDs and sending individual `cancel` requests.

## How We Would Migrate Gradually

### Phase 1

Keep the current Python bot unchanged.

Do not replace `utcxchangelib` yet.

Use the sidecar only in isolated experiments.

### Phase 2

Create a Python adapter with a compatible shape for just the order functions:

- `place_order(...)`
- `cancel_order(...)`
- `cancel_all_open_orders(...)`

Keep market-data consumption in Python if that is easier initially.

### Phase 3

Move more of the live transport into Rust:

- fills
- cancels
- positions
- maybe book updates if we want Python fully off `utcxchangelib`

### Phase 4

Only if it proves useful, add proper Python bindings or keep the sidecar long-term.

## Recommended First Swap

When we are ready to use this from Python, the first safe swap is:

- keep all current signal generation in Python,
- keep current bot config and logic in Python,
- replace only direct order submission/cancel calls with sidecar commands.

That gives us most of the client-side latency benefit while minimizing strategy rewrite risk.

## Operational Notes

- The sidecar currently assumes it is the owner of the orders it submits.
- Shutdown cleanup only targets the sidecar's locally tracked open orders.
- It is intentionally minimal and should be treated as an execution transport prototype, not a final production system.

## Next Useful Step

When we want to integrate for real, the next repo change should be:

1. add a tiny Python `RustSidecarClient` wrapper,
2. add one dry-run strategy path that talks to the sidecar,
3. compare that path against current `utcxchangelib` behavior in a controlled smoke test.
