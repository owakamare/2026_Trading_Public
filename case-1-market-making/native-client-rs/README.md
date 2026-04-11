# UTC Native Client (Rust Prototype)

This is a first-pass native Rust client prototype for the UTC exchange protocol used by `utcxchangelib`.

It is intentionally focused on transport/execution plumbing:
- opens `manager.Client/Start` bidirectional gRPC stream,
- authenticates with username/password,
- sends limit orders, market orders, cancels, and swaps,
- reads/logs fills, cancels, book updates, position updates, news, and other exchange messages,
- keeps minimal local `order_id` + open-order + position/cash tracking.

There is also now a sidecar-oriented binary for future Python integration:

- binary: `sidecar`
- integration notes: [SIDECAR_INTEGRATION.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/native-client-rs/SIDECAR_INTEGRATION.md)

There is also now a direct Rust port of the legacy ETF swap arb bot:

- binary: `old_etf_swap_arb`
- source: [old_etf_swap_arb.rs](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/native-client-rs/src/bin/old_etf_swap_arb.rs)

## Protocol Source

`proto/service.proto` is reconstructed from the serialized descriptor in:

- `/users/8/joh22439/.local/lib/python3.12/site-packages/utcxchangelib/service_pb2.py`
- `/users/8/joh22439/.local/lib/python3.12/site-packages/utcxchangelib/service_pb2_grpc.py`
- `/users/8/joh22439/.local/lib/python3.12/site-packages/utcxchangelib/xchange_client.py`

The field numbers and message names were recovered directly from the generated descriptor metadata to preserve wire compatibility.

## Build

```bash
cd case-1-market-making/native-client-rs
cargo build
```

## Run

```bash
cd case-1-market-making/native-client-rs
cargo run -- --host HOST:3333 --username USERNAME --password PASSWORD
```

You can also provide environment variables:

- `UTC_HOST`
- `UTC_USERNAME`
- `UTC_PASSWORD`

## Runtime Commands

Once running, type commands in stdin:

- `limit SYMBOL QTY buy|sell PX`
- `market SYMBOL QTY buy|sell`
- `cancel ORDER_ID`
- `swap NAME QTY`
- `state`
- `help`
- `quit`

## Sidecar Mode

The sidecar binary is intended for future Python orchestration:

```bash
cd case-1-market-making/native-client-rs
cargo run --release --bin sidecar -- --host HOST:3333 --username USERNAME --password PASSWORD
```

It reads JSONL commands on `stdin` and emits JSONL events on `stdout`.
See [SIDECAR_INTEGRATION.md](/users/8/joh22439/home/personal/UChicago-Trading-Competiton/case-1-market-making/native-client-rs/SIDECAR_INTEGRATION.md) for the protocol and migration plan.

## ETF Swap Arb Bot

The Rust port of the legacy ETF swap arb bot can be run from the repo root with:

```bash
cargo run --manifest-path case-1-market-making/native-client-rs/Cargo.toml --release --bin old_etf_swap_arb -- \
  --env-file case-1-market-making/.env \
  --duration 900 \
  --min-arb-profit 2.0 \
  --max-arb-size 20 \
  --post-legs-settle-seconds 0.35 \
  --check-interval-seconds 0.05 \
  --cooldown-after-arb-seconds 0.05 \
  --log-dir case-1-market-making/logs/etf-swap-arb-rust-$(date +%Y%m%d-%H%M%S)
```

It keeps the legacy strategy shape:

- watches `A`, `B`, `C`, and `ETF`
- uses the current 2026 exchange stream and swap interface
- submits 4 entry legs, then streams `toETF` / `fromETF` swaps every time fill/position events create newly clean inventory, up to `--post-legs-settle-seconds`
- tracks pending swap requests so the same clean inventory is not double-submitted while waiting for exchange responses
- writes `strategy.log`, `events.jsonl`, and `run_params.json` into the chosen log directory

## Known Gaps (Prototype Scope)

- No reconnect/backoff strategy yet.
- No dedicated market-making strategy logic (this is transport/execution plumbing only).
- No persistence/replay of events.
- Local order/position tracking is intentionally minimal and should be treated as best-effort client state.

## Verification Note

In this workspace session:

- `cargo build --release --bin sidecar` completed successfully
- `target/release/sidecar --help` was checked locally
