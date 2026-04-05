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

## Known Gaps (Prototype Scope)

- No reconnect/backoff strategy yet.
- No dedicated market-making strategy logic (this is transport/execution plumbing only).
- No persistence/replay of events.
- Local order/position tracking is intentionally minimal and should be treated as best-effort client state.

## Verification Note

In this workspace session:

- `cargo build --release --bin sidecar` completed successfully
- `target/release/sidecar --help` was checked locally
