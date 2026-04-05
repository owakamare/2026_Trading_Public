use std::collections::{BTreeMap, HashMap};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use clap::{Parser, ValueEnum};
use serde::Serialize;
use tokio::sync::{mpsc, oneshot, Mutex};
use tokio_stream::wrappers::ReceiverStream;
use tokio_stream::Stream;
use tokio_stream::StreamExt;
use tonic::transport::Server;
use tonic::{async_trait, Request, Response, Status};

pub mod manager {
    tonic::include_proto!("manager");
}

use manager::client_server::{Client, ClientServer};
use manager::exchange_message_to_client::Body as InboundBody;

#[derive(Clone, Debug, ValueEnum)]
enum OrderBehavior {
    Fill,
    Open,
}

#[derive(Parser, Debug, Clone)]
#[command(name = "mock-exchange")]
struct Cli {
    #[arg(long, default_value = "127.0.0.1:50051")]
    addr: String,
    #[arg(long, default_value_t = 500)]
    response_delay_us: u64,
    #[arg(long, default_value_t = 0)]
    book_updates: u64,
    #[arg(long, default_value_t = 0)]
    book_interval_us: u64,
    #[arg(long, default_value_t = 0)]
    initial_book_delay_ms: u64,
    #[arg(long, default_value = "C")]
    book_symbol: String,
    #[arg(long, value_enum, default_value_t = OrderBehavior::Fill)]
    order_behavior: OrderBehavior,
    #[arg(long)]
    report: Option<PathBuf>,
}

#[derive(Default, Serialize)]
struct ServerReport {
    config: BTreeMap<String, String>,
    received_counts: BTreeMap<String, u64>,
    sent_counts: BTreeMap<String, u64>,
    first_receive_wall_ns: Option<u128>,
    last_receive_wall_ns: Option<u128>,
    first_send_wall_ns: Option<u128>,
    last_send_wall_ns: Option<u128>,
    last_sent_index: u64,
}

#[derive(Clone)]
struct SharedReport(Arc<Mutex<ServerReport>>);

impl SharedReport {
    async fn note_receive(&self, kind: &str) {
        let now = wall_time_ns();
        let mut report = self.0.lock().await;
        *report.received_counts.entry(kind.to_string()).or_insert(0) += 1;
        report.first_receive_wall_ns.get_or_insert(now);
        report.last_receive_wall_ns = Some(now);
    }

    async fn note_send(&self, kind: &str, index: u64) {
        let now = wall_time_ns();
        let mut report = self.0.lock().await;
        *report.sent_counts.entry(kind.to_string()).or_insert(0) += 1;
        report.first_send_wall_ns.get_or_insert(now);
        report.last_send_wall_ns = Some(now);
        report.last_sent_index = index;
    }
}

#[derive(Clone)]
struct MockExchange {
    config: Cli,
    next_index: Arc<AtomicU64>,
    report: SharedReport,
    shutdown_tx: Arc<Mutex<Option<oneshot::Sender<()>>>>,
}

#[derive(Clone)]
struct LocalOrder {
    symbol: String,
    side: i32,
    remaining_qty: u64,
}

#[derive(Default)]
struct ConnectionState {
    user: String,
    open_orders: HashMap<String, LocalOrder>,
    positions: HashMap<String, i64>,
    cash: i64,
}

type OutboundItem = Result<manager::ExchangeMessageToClient, Status>;
type OutboundStream = Pin<Box<dyn Stream<Item = OutboundItem> + Send>>;

#[async_trait]
impl Client for MockExchange {
    type StartStream = OutboundStream;

    async fn start(
        &self,
        request: Request<tonic::Streaming<manager::ClientMessageToExchange>>,
    ) -> Result<Response<Self::StartStream>, Status> {
        let mut inbound = request.into_inner();
        let (tx, rx) = mpsc::channel::<OutboundItem>(4096);
        let config = self.config.clone();
        let report = self.report.clone();
        let next_index = self.next_index.clone();
        let shutdown_tx = self.shutdown_tx.clone();

        tokio::spawn(async move {
            let state = Arc::new(Mutex::new(ConnectionState::default()));
            let mut started_book_flood = false;

            while let Some(message) = inbound.next().await {
                match message {
                    Ok(msg) => {
                        let body = msg.body;
                        let kind = outbound_kind_name_from_client(body.as_ref());
                        report.note_receive(kind).await;

                        match body {
                            Some(manager::client_message_to_exchange::Body::Authenticate(auth)) => {
                                {
                                    let mut guard = state.lock().await;
                                    guard.user = auth.username.clone();
                                }
                                if send_authenticated(&tx, &next_index, &report, true)
                                    .await
                                    .is_err()
                                {
                                    break;
                                }
                                if send_position_snapshot(&tx, &next_index, &report, &state)
                                    .await
                                    .is_err()
                                {
                                    break;
                                }
                                if !started_book_flood && config.book_updates > 0 {
                                    started_book_flood = true;
                                    tokio::spawn(spawn_book_flood(
                                        tx.clone(),
                                        next_index.clone(),
                                        report.clone(),
                                        config.clone(),
                                    ));
                                }
                            }
                            Some(manager::client_message_to_exchange::Body::NewOrder(req)) => {
                                let (qty, symbol, side, order_id) = {
                                    let qty = match &req.kind {
                                        Some(manager::new_order_request::Kind::Limit(limit)) => {
                                            limit.qty
                                        }
                                        Some(manager::new_order_request::Kind::Market(market)) => {
                                            market.qty
                                        }
                                        None => 0,
                                    };
                                    (qty, req.symbol.clone(), req.side, req.id.clone())
                                };

                                {
                                    let mut guard = state.lock().await;
                                    guard.open_orders.insert(
                                        order_id.clone(),
                                        LocalOrder {
                                            symbol: symbol.clone(),
                                            side,
                                            remaining_qty: qty,
                                        },
                                    );
                                }

                                if matches!(config.order_behavior, OrderBehavior::Fill) {
                                    tokio::spawn(schedule_fill(
                                        tx.clone(),
                                        next_index.clone(),
                                        report.clone(),
                                        state.clone(),
                                        order_id,
                                        Duration::from_micros(config.response_delay_us),
                                    ));
                                }
                            }
                            Some(manager::client_message_to_exchange::Body::CancelOrder(
                                cancel,
                            )) => {
                                tokio::spawn(schedule_cancel_response(
                                    tx.clone(),
                                    next_index.clone(),
                                    report.clone(),
                                    state.clone(),
                                    cancel.id.clone(),
                                    Duration::from_micros(config.response_delay_us),
                                ));
                            }
                            Some(manager::client_message_to_exchange::Body::Swap(swap)) => {
                                if send_swap_response(&tx, &next_index, &report, swap)
                                    .await
                                    .is_err()
                                {
                                    break;
                                }
                            }
                            None => {}
                        }
                    }
                    Err(err) => {
                        eprintln!("mock_exchange inbound stream error: {err}");
                        break;
                    }
                }
            }

            if let Some(tx) = shutdown_tx.lock().await.take() {
                let _ = tx.send(());
            }
        });

        Ok(Response::new(
            Box::pin(ReceiverStream::new(rx)) as Self::StartStream
        ))
    }
}

async fn spawn_book_flood(
    tx: mpsc::Sender<OutboundItem>,
    next_index: Arc<AtomicU64>,
    report: SharedReport,
    config: Cli,
) {
    if config.initial_book_delay_ms > 0 {
        tokio::time::sleep(Duration::from_millis(config.initial_book_delay_ms)).await;
    }

    for i in 0..config.book_updates {
        let side = if i % 2 == 0 {
            manager::book_update::Side::Buy as i32
        } else {
            manager::book_update::Side::Sell as i32
        };
        let update = manager::BookUpdate {
            symbol: config.book_symbol.clone(),
            side,
            px: 1000 + (i % 25),
            dq: 1,
        };

        if send_message(
            &tx,
            &next_index,
            &report,
            InboundBody::BookUpdate(update),
            "book_update",
        )
        .await
        .is_err()
        {
            return;
        }

        if config.book_interval_us > 0 {
            tokio::time::sleep(Duration::from_micros(config.book_interval_us)).await;
        }
    }
}

async fn schedule_fill(
    tx: mpsc::Sender<OutboundItem>,
    next_index: Arc<AtomicU64>,
    report: SharedReport,
    state: Arc<Mutex<ConnectionState>>,
    order_id: String,
    delay: Duration,
) {
    if !delay.is_zero() {
        tokio::time::sleep(delay).await;
    }

    let fill_context = {
        let mut guard = state.lock().await;
        let order = guard.open_orders.remove(&order_id);
        order.map(|order| {
            let qty = order.remaining_qty;
            let px = 1000_u64;
            let side_sign = if order.side == manager::new_order_request::Side::Buy as i32 {
                1_i64
            } else {
                -1_i64
            };
            let position = guard.positions.entry(order.symbol.clone()).or_insert(0);
            *position += side_sign * qty as i64;
            guard.cash -= side_sign * (qty as i64) * (px as i64);
            (
                order.symbol,
                qty,
                px,
                guard.user.clone(),
                *position,
                guard.cash,
            )
        })
    };

    let Some((symbol, qty, px, user, position_value, cash_value)) = fill_context else {
        return;
    };

    let fill = manager::OrderFillMessage {
        id: order_id.clone(),
        qty,
        px,
    };
    if send_message(
        &tx,
        &next_index,
        &report,
        InboundBody::OrderFill(fill),
        "order_fill",
    )
    .await
    .is_err()
    {
        return;
    }

    let cash_update = manager::CashUpdate {
        user: user.clone(),
        value: cash_value,
    };
    if send_message(
        &tx,
        &next_index,
        &report,
        InboundBody::CashUpdate(cash_update),
        "cash_update",
    )
    .await
    .is_err()
    {
        return;
    }

    let position_update = manager::PositionUpdate {
        user,
        symbol,
        value: position_value,
    };
    let _ = send_message(
        &tx,
        &next_index,
        &report,
        InboundBody::PositionUpdate(position_update),
        "position_update",
    )
    .await;
}

async fn schedule_cancel_response(
    tx: mpsc::Sender<OutboundItem>,
    next_index: Arc<AtomicU64>,
    report: SharedReport,
    state: Arc<Mutex<ConnectionState>>,
    order_id: String,
    delay: Duration,
) {
    if !delay.is_zero() {
        tokio::time::sleep(delay).await;
    }

    let found = state.lock().await.open_orders.remove(&order_id).is_some();
    let response = if found {
        manager::CancelOrderResponse {
            id: order_id,
            result: Some(manager::cancel_order_response::Result::Ok(
                prost_types::Empty {},
            )),
        }
    } else {
        manager::CancelOrderResponse {
            id: order_id,
            result: Some(manager::cancel_order_response::Result::Error(
                "unknown_order".to_string(),
            )),
        }
    };

    let _ = send_message(
        &tx,
        &next_index,
        &report,
        InboundBody::CancelResponse(response),
        "cancel_response",
    )
    .await;
}

async fn send_authenticated(
    tx: &mpsc::Sender<OutboundItem>,
    next_index: &Arc<AtomicU64>,
    report: &SharedReport,
    success: bool,
) -> Result<(), ()> {
    let auth = manager::AuthenticateResponse { success };
    send_message(
        tx,
        next_index,
        report,
        InboundBody::Authenticated(auth),
        "authenticated",
    )
    .await
}

async fn send_position_snapshot(
    tx: &mpsc::Sender<OutboundItem>,
    next_index: &Arc<AtomicU64>,
    report: &SharedReport,
    state: &Arc<Mutex<ConnectionState>>,
) -> Result<(), ()> {
    let guard = state.lock().await;
    let positions = guard
        .positions
        .iter()
        .map(|(symbol, value)| manager::Position {
            symbol: symbol.clone(),
            position: *value,
        })
        .collect();
    let snapshot = manager::PositionResponse {
        cash: guard.cash,
        positions,
    };
    drop(guard);

    send_message(
        tx,
        next_index,
        report,
        InboundBody::PositionSnapshot(snapshot),
        "position_snapshot",
    )
    .await
}

async fn send_swap_response(
    tx: &mpsc::Sender<OutboundItem>,
    next_index: &Arc<AtomicU64>,
    report: &SharedReport,
    request: manager::SwapRequest,
) -> Result<(), ()> {
    let response = manager::SwapResponse {
        request: Some(request),
        result: Some(manager::swap_response::Result::Ok(prost_types::Empty {})),
    };
    send_message(
        tx,
        next_index,
        report,
        InboundBody::SwapResponse(response),
        "swap_response",
    )
    .await
}

async fn send_message(
    tx: &mpsc::Sender<OutboundItem>,
    next_index: &Arc<AtomicU64>,
    report: &SharedReport,
    body: InboundBody,
    kind: &str,
) -> Result<(), ()> {
    let index = next_index.fetch_add(1, Ordering::Relaxed);
    report.note_send(kind, index).await;
    let msg = manager::ExchangeMessageToClient {
        index,
        body: Some(body),
    };
    tx.send(Ok(msg)).await.map_err(|_| ())
}

fn outbound_kind_name_from_client(
    body: Option<&manager::client_message_to_exchange::Body>,
) -> &'static str {
    match body {
        Some(manager::client_message_to_exchange::Body::Authenticate(_)) => "authenticate",
        Some(manager::client_message_to_exchange::Body::NewOrder(_)) => "new_order",
        Some(manager::client_message_to_exchange::Body::CancelOrder(_)) => "cancel_order",
        Some(manager::client_message_to_exchange::Body::Swap(_)) => "swap",
        None => "empty",
    }
}

fn wall_time_ns() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos()
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let cli = Cli::parse();
    let addr: SocketAddr = cli.addr.parse()?;
    let next_index = Arc::new(AtomicU64::new(1));
    let report = SharedReport(Arc::new(Mutex::new(ServerReport {
        config: BTreeMap::from([
            ("addr".to_string(), cli.addr.clone()),
            (
                "response_delay_us".to_string(),
                cli.response_delay_us.to_string(),
            ),
            ("book_updates".to_string(), cli.book_updates.to_string()),
            (
                "book_interval_us".to_string(),
                cli.book_interval_us.to_string(),
            ),
            (
                "initial_book_delay_ms".to_string(),
                cli.initial_book_delay_ms.to_string(),
            ),
            ("book_symbol".to_string(), cli.book_symbol.clone()),
            (
                "order_behavior".to_string(),
                match cli.order_behavior {
                    OrderBehavior::Fill => "fill".to_string(),
                    OrderBehavior::Open => "open".to_string(),
                },
            ),
        ]),
        ..ServerReport::default()
    })));

    let (shutdown_tx, shutdown_rx) = oneshot::channel();
    let exchange = MockExchange {
        config: cli.clone(),
        next_index,
        report: report.clone(),
        shutdown_tx: Arc::new(Mutex::new(Some(shutdown_tx))),
    };

    println!("mock_exchange_listening addr={}", cli.addr);
    Server::builder()
        .add_service(ClientServer::new(exchange))
        .serve_with_shutdown(addr, async {
            let _ = shutdown_rx.await;
        })
        .await?;

    if let Some(path) = cli.report {
        let payload = serde_json::to_string_pretty(&*report.0.lock().await)?;
        std::fs::write(path, payload)?;
    }

    Ok(())
}
