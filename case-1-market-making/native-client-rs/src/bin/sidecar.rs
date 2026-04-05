use std::collections::HashMap;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, Context, Result};
use clap::Parser;
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::io::{self, AsyncBufReadExt, AsyncWriteExt, BufReader, BufWriter};
use tokio::sync::{mpsc, Mutex, Notify};
use tokio_stream::wrappers::ReceiverStream;
use tonic::transport::Channel;
use tonic::Request;

pub mod manager {
    tonic::include_proto!("manager");
}

use manager::client_client::ClientClient;
use manager::client_message_to_exchange::Body as OutboundBody;
use manager::exchange_message_to_client::Body as InboundBody;
use manager::new_order_request::Kind as NewOrderKind;

#[derive(Parser, Debug)]
#[command(name = "utc-sidecar")]
#[command(about = "JSONL sidecar process for the UTC exchange")]
struct Cli {
    #[arg(long, env = "UTC_HOST")]
    host: String,
    #[arg(long, env = "UTC_USERNAME")]
    username: String,
    #[arg(long, env = "UTC_PASSWORD")]
    password: String,
    #[arg(long, default_value_t = true)]
    cancel_open_on_shutdown: bool,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum SidecarCommand {
    SubmitLimit {
        request_id: Option<String>,
        symbol: String,
        qty: u64,
        side: String,
        px: u64,
    },
    SubmitMarket {
        request_id: Option<String>,
        symbol: String,
        qty: u64,
        side: String,
    },
    Cancel {
        request_id: Option<String>,
        order_id: String,
    },
    Swap {
        request_id: Option<String>,
        name: String,
        qty: u64,
    },
    Snapshot {
        request_id: Option<String>,
    },
    Ping {
        request_id: Option<String>,
    },
    Shutdown {
        request_id: Option<String>,
    },
}

#[derive(Debug, Clone)]
struct LocalOrder {
    symbol: String,
    side: i32,
    remaining_qty: u64,
    is_market: bool,
}

#[derive(Debug, Default)]
struct SidecarState {
    next_order_id: u64,
    auth_success: bool,
    cash: i64,
    positions: HashMap<String, i64>,
    open_orders: HashMap<String, LocalOrder>,
    last_index: u64,
}

impl SidecarState {
    fn new() -> Self {
        Self {
            next_order_id: current_epoch_millis(),
            ..Self::default()
        }
    }

    fn reserve_order_id(&mut self) -> String {
        let id = self.next_order_id;
        self.next_order_id = self.next_order_id.saturating_add(1);
        id.to_string()
    }

    fn snapshot_value(&self, request_id: Option<&str>) -> Value {
        let mut positions = self
            .positions
            .iter()
            .map(|(symbol, value)| (symbol.clone(), json!(value)))
            .collect::<serde_json::Map<String, Value>>();
        positions.insert("cash".to_string(), json!(self.cash));

        let open_orders = self
            .open_orders
            .iter()
            .map(|(order_id, order)| {
                json!({
                    "order_id": order_id,
                    "symbol": order.symbol,
                    "side": side_name(order.side),
                    "remaining_qty": order.remaining_qty,
                    "is_market": order.is_market,
                })
            })
            .collect::<Vec<_>>();

        json!({
            "type": "snapshot",
            "request_id": request_id,
            "wall_time_ns": wall_time_ns(),
            "auth_success": self.auth_success,
            "last_index": self.last_index,
            "positions": positions,
            "open_orders": open_orders,
        })
    }
}

type SharedState = Arc<Mutex<SidecarState>>;
type OutputTx = mpsc::Sender<Value>;

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    let endpoint = normalize_host(&cli.host);

    let channel = Channel::from_shared(endpoint.clone())
        .context("invalid host URI")?
        .connect()
        .await
        .with_context(|| format!("failed to connect to {endpoint}"))?;

    let mut client = ClientClient::new(channel);
    let (exchange_tx, exchange_rx) = mpsc::channel::<manager::ClientMessageToExchange>(2048);
    let (output_tx, output_rx) = mpsc::channel::<Value>(4096);
    let shutdown = Arc::new(Notify::new());
    let state: SharedState = Arc::new(Mutex::new(SidecarState::new()));

    let writer_task = tokio::spawn(output_writer(output_rx));

    emit(
        &output_tx,
        json!({
            "type": "sidecar_started",
            "wall_time_ns": wall_time_ns(),
            "host": cli.host,
            "username": cli.username,
            "cancel_open_on_shutdown": cli.cancel_open_on_shutdown,
        }),
    )
    .await;

    let request_stream = ReceiverStream::new(exchange_rx);
    let response = client.start(Request::new(request_stream)).await?;
    let mut inbound = response.into_inner();

    send_auth(&exchange_tx, &cli.username, &cli.password).await?;
    emit(
        &output_tx,
        json!({
            "type": "auth_sent",
            "wall_time_ns": wall_time_ns(),
        }),
    )
    .await;

    let command_task = tokio::spawn(command_loop(
        exchange_tx.clone(),
        output_tx.clone(),
        state.clone(),
        shutdown.clone(),
    ));

    loop {
        tokio::select! {
            _ = shutdown.notified() => {
                break;
            }
            maybe_msg = inbound.message() => {
                match maybe_msg {
                    Ok(Some(msg)) => {
                        handle_incoming(msg, &state, &output_tx).await;
                    }
                    Ok(None) => {
                        emit(
                            &output_tx,
                            json!({
                                "type": "exchange_closed",
                                "wall_time_ns": wall_time_ns(),
                            }),
                        ).await;
                        break;
                    }
                    Err(err) => {
                        emit(
                            &output_tx,
                            json!({
                                "type": "sidecar_error",
                                "wall_time_ns": wall_time_ns(),
                                "message": format!("exchange stream error: {err}"),
                            }),
                        ).await;
                        break;
                    }
                }
            }
        }
    }

    if cli.cancel_open_on_shutdown {
        cleanup_open_orders(&exchange_tx, state.clone(), &output_tx).await;
    }

    command_task.abort();
    drop(exchange_tx);
    drop(output_tx);
    let _ = writer_task.await;
    Ok(())
}

async fn command_loop(
    exchange_tx: mpsc::Sender<manager::ClientMessageToExchange>,
    output_tx: OutputTx,
    state: SharedState,
    shutdown: Arc<Notify>,
) -> Result<()> {
    let stdin = BufReader::new(io::stdin());
    let mut lines = stdin.lines();

    while let Some(line) = lines.next_line().await? {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let parsed: Result<SidecarCommand, _> = serde_json::from_str(trimmed);
        let command = match parsed {
            Ok(command) => command,
            Err(err) => {
                emit(
                    &output_tx,
                    json!({
                        "type": "command_error",
                        "wall_time_ns": wall_time_ns(),
                        "message": format!("invalid command json: {err}"),
                        "raw": trimmed,
                    }),
                )
                .await;
                continue;
            }
        };

        match command {
            SidecarCommand::SubmitLimit {
                request_id,
                symbol,
                qty,
                side,
                px,
            } => {
                let side = match parse_side(&side) {
                    Ok(side) => side,
                    Err(err) => {
                        emit(
                            &output_tx,
                            json!({
                                "type": "command_error",
                                "request_id": request_id,
                                "wall_time_ns": wall_time_ns(),
                                "message": err.to_string(),
                            }),
                        )
                        .await;
                        continue;
                    }
                };
                let result = submit_order(
                    &exchange_tx,
                    &output_tx,
                    &state,
                    request_id.as_deref(),
                    symbol,
                    qty,
                    side,
                    Some(px),
                )
                .await;
                if let Err(err) = result {
                    emit(
                        &output_tx,
                        json!({
                            "type": "command_error",
                            "request_id": request_id,
                            "wall_time_ns": wall_time_ns(),
                            "message": err.to_string(),
                        }),
                    )
                    .await;
                }
            }
            SidecarCommand::SubmitMarket {
                request_id,
                symbol,
                qty,
                side,
            } => {
                let side = match parse_side(&side) {
                    Ok(side) => side,
                    Err(err) => {
                        emit(
                            &output_tx,
                            json!({
                                "type": "command_error",
                                "request_id": request_id,
                                "wall_time_ns": wall_time_ns(),
                                "message": err.to_string(),
                            }),
                        )
                        .await;
                        continue;
                    }
                };
                let result = submit_order(
                    &exchange_tx,
                    &output_tx,
                    &state,
                    request_id.as_deref(),
                    symbol,
                    qty,
                    side,
                    None,
                )
                .await;
                if let Err(err) = result {
                    emit(
                        &output_tx,
                        json!({
                            "type": "command_error",
                            "request_id": request_id,
                            "wall_time_ns": wall_time_ns(),
                            "message": err.to_string(),
                        }),
                    )
                    .await;
                }
            }
            SidecarCommand::Cancel {
                request_id,
                order_id,
            } => {
                let request = manager::ClientMessageToExchange {
                    body: Some(OutboundBody::CancelOrder(manager::CancelOrderRequest {
                        id: order_id.clone(),
                    })),
                };
                if exchange_tx.send(request).await.is_err() {
                    emit(
                        &output_tx,
                        json!({
                            "type": "command_error",
                            "request_id": request_id,
                            "wall_time_ns": wall_time_ns(),
                            "message": "failed to send cancel request",
                            "order_id": order_id,
                        }),
                    )
                    .await;
                    continue;
                }
                emit(
                    &output_tx,
                    json!({
                        "type": "cancel_sent",
                        "request_id": request_id,
                        "wall_time_ns": wall_time_ns(),
                        "order_id": order_id,
                    }),
                )
                .await;
            }
            SidecarCommand::Swap {
                request_id,
                name,
                qty,
            } => {
                let request = manager::ClientMessageToExchange {
                    body: Some(OutboundBody::Swap(manager::SwapRequest {
                        name: name.clone(),
                        qty,
                    })),
                };
                if exchange_tx.send(request).await.is_err() {
                    emit(
                        &output_tx,
                        json!({
                            "type": "command_error",
                            "request_id": request_id,
                            "wall_time_ns": wall_time_ns(),
                            "message": "failed to send swap request",
                            "name": name,
                        }),
                    )
                    .await;
                    continue;
                }
                emit(
                    &output_tx,
                    json!({
                        "type": "swap_sent",
                        "request_id": request_id,
                        "wall_time_ns": wall_time_ns(),
                        "name": name,
                        "qty": qty,
                    }),
                )
                .await;
            }
            SidecarCommand::Snapshot { request_id } => {
                let snapshot = state.lock().await.snapshot_value(request_id.as_deref());
                emit(&output_tx, snapshot).await;
            }
            SidecarCommand::Ping { request_id } => {
                emit(
                    &output_tx,
                    json!({
                        "type": "pong",
                        "request_id": request_id,
                        "wall_time_ns": wall_time_ns(),
                    }),
                )
                .await;
            }
            SidecarCommand::Shutdown { request_id } => {
                emit(
                    &output_tx,
                    json!({
                        "type": "shutdown_requested",
                        "request_id": request_id,
                        "wall_time_ns": wall_time_ns(),
                    }),
                )
                .await;
                shutdown.notify_waiters();
                break;
            }
        }
    }

    shutdown.notify_waiters();
    Ok(())
}

async fn submit_order(
    exchange_tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    output_tx: &OutputTx,
    state: &SharedState,
    request_id: Option<&str>,
    symbol: String,
    qty: u64,
    side: manager::new_order_request::Side,
    px: Option<u64>,
) -> Result<()> {
    let (order_id, side_i32) = {
        let mut guard = state.lock().await;
        let order_id = guard.reserve_order_id();
        let side_i32 = side as i32;
        guard.open_orders.insert(
            order_id.clone(),
            LocalOrder {
                symbol: symbol.clone(),
                side: side_i32,
                remaining_qty: qty,
                is_market: px.is_none(),
            },
        );
        (order_id, side_i32)
    };

    let kind = match px {
        Some(price) => Some(NewOrderKind::Limit(manager::LimitOrder { qty, px: price })),
        None => Some(NewOrderKind::Market(manager::MarketOrder { qty })),
    };

    let request = manager::ClientMessageToExchange {
        body: Some(OutboundBody::NewOrder(manager::NewOrderRequest {
            symbol: symbol.clone(),
            id: order_id.clone(),
            side: side_i32,
            kind,
        })),
    };

    if exchange_tx.send(request).await.is_err() {
        state.lock().await.open_orders.remove(&order_id);
        return Err(anyhow!("failed to send new order request"));
    }

    emit(
        output_tx,
        json!({
            "type": "submit_ack",
            "request_id": request_id,
            "wall_time_ns": wall_time_ns(),
            "order_id": order_id,
            "symbol": symbol,
            "qty": qty,
            "side": side_name(side_i32),
            "px": px,
            "is_market": px.is_none(),
        }),
    )
    .await;

    Ok(())
}

async fn send_auth(
    exchange_tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    username: &str,
    password: &str,
) -> Result<()> {
    let auth = manager::AuthenticateRequest {
        username: username.to_string(),
        password: password.to_string(),
    };
    exchange_tx
        .send(manager::ClientMessageToExchange {
            body: Some(OutboundBody::Authenticate(auth)),
        })
        .await
        .map_err(|_| anyhow!("failed to send auth request"))?;
    Ok(())
}

async fn handle_incoming(
    msg: manager::ExchangeMessageToClient,
    state: &SharedState,
    output_tx: &OutputTx,
) {
    let index = msg.index;
    {
        let mut guard = state.lock().await;
        guard.last_index = index;
    }

    match msg.body {
        Some(InboundBody::Authenticated(auth)) => {
            state.lock().await.auth_success = auth.success;
            emit(
                output_tx,
                json!({
                    "type": "authenticated",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "success": auth.success,
                }),
            )
            .await;
        }
        Some(InboundBody::Trade(trade)) => {
            emit(
                output_tx,
                json!({
                    "type": "trade",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "symbol": trade.symbol,
                    "px": trade.px,
                    "qty": trade.qty,
                }),
            )
            .await;
        }
        Some(InboundBody::OrderFill(fill)) => {
            let payload = {
                let mut guard = state.lock().await;
                let mut symbol = "UNKNOWN".to_string();
                let mut side = "unknown".to_string();
                let mut position_value: Option<i64> = None;

                if let Some(order) = guard.open_orders.get(&fill.id).cloned() {
                    symbol = order.symbol.clone();
                    side = side_name(order.side).to_string();
                    let signed_qty = if order.side == manager::new_order_request::Side::Buy as i32 {
                        fill.qty as i64
                    } else {
                        -(fill.qty as i64)
                    };
                    let cash_delta = -(signed_qty * fill.px as i64);
                    let position = guard.positions.entry(order.symbol.clone()).or_insert(0);
                    *position += signed_qty;
                    position_value = Some(*position);
                    guard.cash += cash_delta;

                    let mut should_remove = false;
                    if let Some(existing) = guard.open_orders.get_mut(&fill.id) {
                        existing.remaining_qty = existing.remaining_qty.saturating_sub(fill.qty);
                        should_remove = existing.remaining_qty == 0 && !existing.is_market;
                    }
                    if should_remove {
                        guard.open_orders.remove(&fill.id);
                    }
                }

                json!({
                    "type": "order_fill",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "order_id": fill.id,
                    "symbol": symbol,
                    "side": side,
                    "qty": fill.qty,
                    "px": fill.px,
                    "cash": guard.cash,
                    "position": position_value,
                })
            };
            emit(output_tx, payload).await;
        }
        Some(InboundBody::OrderRejected(rej)) => {
            state.lock().await.open_orders.remove(&rej.id);
            emit(
                output_tx,
                json!({
                    "type": "order_rejected",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "order_id": rej.id,
                    "reason": rej.reason,
                }),
            )
            .await;
        }
        Some(InboundBody::CancelResponse(resp)) => {
            let success = matches!(
                resp.result,
                Some(manager::cancel_order_response::Result::Ok(_))
            );
            if success {
                state.lock().await.open_orders.remove(&resp.id);
            }
            let error = match resp.result {
                Some(manager::cancel_order_response::Result::Error(err)) => Some(err),
                _ => None,
            };
            emit(
                output_tx,
                json!({
                    "type": "cancel_response",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "order_id": resp.id,
                    "success": success,
                    "error": error,
                }),
            )
            .await;
        }
        Some(InboundBody::SwapResponse(resp)) => {
            let success = matches!(resp.result, Some(manager::swap_response::Result::Ok(_)));
            let error = match resp.result {
                Some(manager::swap_response::Result::Error(err)) => Some(err),
                _ => None,
            };
            emit(
                output_tx,
                json!({
                    "type": "swap_response",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "name": resp.request.name,
                    "qty": resp.request.qty,
                    "success": success,
                    "error": error,
                }),
            )
            .await;
        }
        Some(InboundBody::BookSnapshot(book)) => {
            emit(
                output_tx,
                json!({
                    "type": "book_snapshot",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "symbol": book.symbol,
                    "bids": book.bids.iter().map(|level| json!({"px": level.px, "qty": level.qty})).collect::<Vec<_>>(),
                    "asks": book.asks.iter().map(|level| json!({"px": level.px, "qty": level.qty})).collect::<Vec<_>>(),
                }),
            )
            .await;
        }
        Some(InboundBody::BookUpdate(update)) => {
            emit(
                output_tx,
                json!({
                    "type": "book_update",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "symbol": update.symbol,
                    "side": if update.side == manager::book_update::Side::Buy as i32 { "buy" } else { "sell" },
                    "px": update.px,
                    "dq": update.dq,
                }),
            )
            .await;
        }
        Some(InboundBody::PositionSnapshot(snapshot)) => {
            let payload = {
                let mut guard = state.lock().await;
                guard.positions.clear();
                for position in snapshot.positions {
                    guard.positions.insert(position.symbol, position.position);
                }
                guard.cash = snapshot.cash;
                guard.snapshot_value(None)
            };
            emit(output_tx, payload).await;
        }
        Some(InboundBody::NewsEvent(news)) => {
            emit(
                output_tx,
                json!({
                    "type": "news_event",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "tick": news.tick,
                    "symbol": news.symbol,
                    "payload": news_to_value(news),
                }),
            )
            .await;
        }
        Some(InboundBody::MarketResolved(msg)) => {
            emit(
                output_tx,
                json!({
                    "type": "market_resolved",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "market_id": msg.market_id,
                    "winning_symbol": msg.winning_symbol,
                    "tick": msg.tick,
                }),
            )
            .await;
        }
        Some(InboundBody::SettlementPayout(msg)) => {
            emit(
                output_tx,
                json!({
                    "type": "settlement_payout",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "user": msg.user,
                    "market_id": msg.market_id,
                    "amount": msg.amount,
                    "tick": msg.tick,
                }),
            )
            .await;
        }
        Some(InboundBody::CashUpdate(msg)) => {
            state.lock().await.cash = msg.value;
            emit(
                output_tx,
                json!({
                    "type": "cash_update",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "user": msg.user,
                    "value": msg.value,
                }),
            )
            .await;
        }
        Some(InboundBody::PositionUpdate(msg)) => {
            state
                .lock()
                .await
                .positions
                .insert(msg.symbol.clone(), msg.value);
            emit(
                output_tx,
                json!({
                    "type": "position_update",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "user": msg.user,
                    "symbol": msg.symbol,
                    "value": msg.value,
                }),
            )
            .await;
        }
        Some(InboundBody::Error(err)) => {
            emit(
                output_tx,
                json!({
                    "type": "exchange_error",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                    "reason": err.reason,
                }),
            )
            .await;
        }
        None => {
            emit(
                output_tx,
                json!({
                    "type": "empty_message",
                    "wall_time_ns": wall_time_ns(),
                    "index": index,
                }),
            )
            .await;
        }
    }
}

async fn cleanup_open_orders(
    exchange_tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    state: SharedState,
    output_tx: &OutputTx,
) {
    let cleanup_ids = {
        let guard = state.lock().await;
        guard.open_orders.keys().cloned().collect::<Vec<_>>()
    };

    if cleanup_ids.is_empty() {
        emit(
            output_tx,
            json!({
                "type": "sidecar_stopped",
                "wall_time_ns": wall_time_ns(),
            }),
        )
        .await;
        return;
    }

    for order_id in cleanup_ids {
        let _ = exchange_tx
            .send(manager::ClientMessageToExchange {
                body: Some(OutboundBody::CancelOrder(manager::CancelOrderRequest {
                    id: order_id.clone(),
                })),
            })
            .await;
        emit(
            output_tx,
            json!({
                "type": "cleanup_cancel_sent",
                "wall_time_ns": wall_time_ns(),
                "order_id": order_id,
            }),
        )
        .await;
    }

    tokio::time::sleep(std::time::Duration::from_millis(250)).await;
    emit(
        output_tx,
        json!({
            "type": "sidecar_stopped",
            "wall_time_ns": wall_time_ns(),
        }),
    )
    .await;
}

async fn output_writer(mut rx: mpsc::Receiver<Value>) -> Result<()> {
    let stdout = io::stdout();
    let mut writer = BufWriter::new(stdout);
    while let Some(value) = rx.recv().await {
        writer
            .write_all(serde_json::to_string(&value)?.as_bytes())
            .await?;
        writer.write_all(b"\n").await?;
        writer.flush().await?;
    }
    Ok(())
}

async fn emit(output_tx: &OutputTx, value: Value) {
    let _ = output_tx.send(value).await;
}

fn parse_side(raw: &str) -> Result<manager::new_order_request::Side> {
    match raw.to_ascii_lowercase().as_str() {
        "buy" => Ok(manager::new_order_request::Side::Buy),
        "sell" => Ok(manager::new_order_request::Side::Sell),
        _ => Err(anyhow!("side must be buy or sell")),
    }
}

fn side_name(side: i32) -> &'static str {
    if side == manager::new_order_request::Side::Buy as i32 {
        "buy"
    } else {
        "sell"
    }
}

fn news_to_value(news: manager::NewsEvent) -> Value {
    match news.data {
        Some(manager::news_event::Data::Structured(structured)) => match structured.subtype {
            Some(manager::structured_news::Subtype::Earnings(earnings)) => json!({
                "kind": "structured",
                "subtype": "earnings",
                "asset": earnings.asset,
                "value": earnings.value,
            }),
            Some(manager::structured_news::Subtype::Petition(petition)) => json!({
                "kind": "structured",
                "subtype": "petition",
                "asset": petition.asset,
                "new_signatures": petition.new_signatures,
                "cumulative": petition.cumulative,
            }),
            Some(manager::structured_news::Subtype::CpiPrint(cpi)) => json!({
                "kind": "structured",
                "subtype": "cpi_print",
                "forecast": cpi.forecast,
                "actual": cpi.actual,
            }),
            None => json!({
                "kind": "structured",
                "subtype": null,
            }),
        },
        Some(manager::news_event::Data::Unstructured(unstructured)) => json!({
            "kind": "unstructured",
            "message_type": unstructured.message_type,
            "content": unstructured.content,
        }),
        None => json!({
            "kind": "unknown",
        }),
    }
}

fn normalize_host(host: &str) -> String {
    if host.starts_with("http://") || host.starts_with("https://") {
        host.to_string()
    } else {
        format!("http://{host}")
    }
}

fn wall_time_ns() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos()
}

fn current_epoch_millis() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}
