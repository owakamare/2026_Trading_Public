use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, Context, Result};
use clap::Parser;
use serde::{Deserialize, Serialize};
use tokio::sync::{mpsc, Mutex, Notify};
use tokio::time::{sleep, Duration, Instant};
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
#[command(name = "bench-client")]
struct Cli {
    #[arg(long, env = "UTC_HOST")]
    host: String,
    #[arg(long, env = "UTC_USERNAME")]
    username: String,
    #[arg(long, env = "UTC_PASSWORD")]
    password: String,
    #[arg(long)]
    plan: PathBuf,
    #[arg(long)]
    report: PathBuf,
    #[arg(long, default_value = "rust")]
    client_kind: String,
}

#[derive(Debug, Deserialize)]
struct ActionPlan {
    name: String,
    post_wait_ms: u64,
    actions: Vec<Action>,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Action {
    Limit {
        at_ms: u64,
        order_ref: String,
        symbol: String,
        qty: u64,
        side: String,
        px: u64,
    },
    Market {
        at_ms: u64,
        order_ref: String,
        symbol: String,
        qty: u64,
        side: String,
    },
    Cancel {
        at_ms: u64,
        order_ref: String,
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
struct BenchState {
    next_order_id: u64,
    auth_success: bool,
    auth_response_wall_ns: Option<u128>,
    plan_start_wall_ns: Option<u128>,
    plan_end_wall_ns: Option<u128>,
    first_message_wall_ns: Option<u128>,
    last_message_wall_ns: Option<u128>,
    first_book_update_wall_ns: Option<u128>,
    last_book_update_wall_ns: Option<u128>,
    last_index: u64,
    message_counts: BTreeMap<String, u64>,
    open_orders: HashMap<String, LocalOrder>,
    order_ref_to_id: HashMap<String, String>,
    order_reports: HashMap<String, OrderReport>,
    cancel_reports: HashMap<String, CancelReport>,
    errors: Vec<String>,
}

impl BenchState {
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
}

#[derive(Debug, Serialize, Clone)]
struct OrderReport {
    order_ref: String,
    order_id: String,
    send_start_wall_ns: u128,
    send_end_wall_ns: u128,
    response_wall_ns: Option<u128>,
    response_kind: Option<String>,
}

#[derive(Debug, Serialize, Clone)]
struct CancelReport {
    order_ref: String,
    order_id: String,
    send_start_wall_ns: u128,
    send_end_wall_ns: u128,
    response_wall_ns: Option<u128>,
    response_kind: Option<String>,
}

#[derive(Debug, Serialize)]
struct BenchReport {
    client_kind: String,
    scenario: String,
    auth_success: bool,
    auth_response_wall_ns: Option<u128>,
    plan_start_wall_ns: Option<u128>,
    plan_end_wall_ns: Option<u128>,
    first_message_wall_ns: Option<u128>,
    last_message_wall_ns: Option<u128>,
    first_book_update_wall_ns: Option<u128>,
    last_book_update_wall_ns: Option<u128>,
    last_index: u64,
    message_counts: BTreeMap<String, u64>,
    orders: Vec<OrderReport>,
    cancels: Vec<CancelReport>,
    errors: Vec<String>,
}

type SharedState = Arc<Mutex<BenchState>>;

#[tokio::main]
async fn main() -> Result<()> {
    let cli = Cli::parse();
    let plan: ActionPlan = serde_json::from_str(&fs::read_to_string(&cli.plan)?)?;
    let endpoint = normalize_host(&cli.host);

    let channel = Channel::from_shared(endpoint.clone())
        .context("invalid host URI")?
        .connect()
        .await
        .with_context(|| format!("failed to connect to {endpoint}"))?;

    let mut client = ClientClient::new(channel);
    let (tx, rx) = mpsc::channel::<manager::ClientMessageToExchange>(2048);
    let request_stream = ReceiverStream::new(rx);
    let response = client.start(Request::new(request_stream)).await?;
    let mut inbound = response.into_inner();

    let state: SharedState = Arc::new(Mutex::new(BenchState::new()));
    let auth_notify = Arc::new(Notify::new());

    send_auth(&tx, &cli.username, &cli.password).await?;

    let receive_state = state.clone();
    let receive_auth = auth_notify.clone();
    let inbound_task = tokio::spawn(async move {
        while let Some(msg) = inbound.message().await? {
            handle_incoming(msg, receive_state.clone(), receive_auth.clone()).await;
        }
        Ok::<(), tonic::Status>(())
    });

    tokio::time::timeout(Duration::from_secs(5), auth_notify.notified())
        .await
        .context("timed out waiting for authentication")?;

    run_plan(&tx, state.clone(), &plan).await?;
    sleep(Duration::from_millis(plan.post_wait_ms)).await;

    {
        let mut guard = state.lock().await;
        guard.plan_end_wall_ns = Some(wall_time_ns());
    }

    cleanup_open_orders(&tx, state.clone()).await?;
    sleep(Duration::from_millis(300)).await;

    inbound_task.abort();
    let report = build_report(&cli.client_kind, &plan.name, &state).await;
    fs::write(&cli.report, serde_json::to_string_pretty(&report)?)?;
    Ok(())
}

async fn run_plan(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    state: SharedState,
    plan: &ActionPlan,
) -> Result<()> {
    {
        let mut guard = state.lock().await;
        guard.plan_start_wall_ns = Some(wall_time_ns());
    }
    let start = Instant::now();

    for action in &plan.actions {
        let at_ms = action_at_ms(action);
        let target = start + Duration::from_millis(at_ms);
        let now = Instant::now();
        if target > now {
            sleep(target - now).await;
        }

        match action {
            Action::Limit {
                order_ref,
                symbol,
                qty,
                side,
                px,
                ..
            } => {
                place_order(
                    tx,
                    state.clone(),
                    order_ref.clone(),
                    symbol.clone(),
                    *qty,
                    parse_side(side)?,
                    Some(*px),
                )
                .await?;
            }
            Action::Market {
                order_ref,
                symbol,
                qty,
                side,
                ..
            } => {
                place_order(
                    tx,
                    state.clone(),
                    order_ref.clone(),
                    symbol.clone(),
                    *qty,
                    parse_side(side)?,
                    None,
                )
                .await?;
            }
            Action::Cancel { order_ref, .. } => {
                cancel_order(tx, state.clone(), order_ref).await?;
            }
        }
    }

    Ok(())
}

async fn send_auth(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    username: &str,
    password: &str,
) -> Result<()> {
    let auth = manager::AuthenticateRequest {
        username: username.to_string(),
        password: password.to_string(),
    };
    tx.send(manager::ClientMessageToExchange {
        body: Some(OutboundBody::Authenticate(auth)),
    })
    .await
    .map_err(|_| anyhow!("failed to send auth request"))?;
    Ok(())
}

async fn place_order(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    state: SharedState,
    order_ref: String,
    symbol: String,
    qty: u64,
    side: manager::new_order_request::Side,
    px: Option<u64>,
) -> Result<()> {
    let start_ns = wall_time_ns();
    let (order_id, side_i32) = {
        let mut guard = state.lock().await;
        let order_id = guard.reserve_order_id();
        guard
            .order_ref_to_id
            .insert(order_ref.clone(), order_id.clone());
        guard.open_orders.insert(
            order_id.clone(),
            LocalOrder {
                symbol: symbol.clone(),
                side: side as i32,
                remaining_qty: qty,
                is_market: px.is_none(),
            },
        );
        (order_id, side as i32)
    };

    let kind = match px {
        Some(price) => Some(NewOrderKind::Limit(manager::LimitOrder { qty, px: price })),
        None => Some(NewOrderKind::Market(manager::MarketOrder { qty })),
    };

    let req = manager::NewOrderRequest {
        symbol,
        id: order_id.clone(),
        side: side_i32,
        kind,
    };
    tx.send(manager::ClientMessageToExchange {
        body: Some(OutboundBody::NewOrder(req)),
    })
    .await
    .map_err(|_| anyhow!("failed to send new order"))?;
    let end_ns = wall_time_ns();

    let mut guard = state.lock().await;
    guard.order_reports.insert(
        order_id.clone(),
        OrderReport {
            order_ref,
            order_id,
            send_start_wall_ns: start_ns,
            send_end_wall_ns: end_ns,
            response_wall_ns: None,
            response_kind: None,
        },
    );
    Ok(())
}

async fn cancel_order(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    state: SharedState,
    order_ref: &str,
) -> Result<()> {
    let start_ns = wall_time_ns();
    let order_id = {
        let guard = state.lock().await;
        guard
            .order_ref_to_id
            .get(order_ref)
            .cloned()
            .ok_or_else(|| anyhow!("unknown order_ref {order_ref}"))?
    };

    tx.send(manager::ClientMessageToExchange {
        body: Some(OutboundBody::CancelOrder(manager::CancelOrderRequest {
            id: order_id.clone(),
        })),
    })
    .await
    .map_err(|_| anyhow!("failed to send cancel order"))?;
    let end_ns = wall_time_ns();

    let mut guard = state.lock().await;
    guard.cancel_reports.insert(
        order_id.clone(),
        CancelReport {
            order_ref: order_ref.to_string(),
            order_id,
            send_start_wall_ns: start_ns,
            send_end_wall_ns: end_ns,
            response_wall_ns: None,
            response_kind: None,
        },
    );
    Ok(())
}

async fn handle_incoming(
    msg: manager::ExchangeMessageToClient,
    state: SharedState,
    auth_notify: Arc<Notify>,
) {
    let now = wall_time_ns();
    let idx = msg.index;
    let body = msg.body;

    {
        let mut guard = state.lock().await;
        guard.first_message_wall_ns.get_or_insert(now);
        guard.last_message_wall_ns = Some(now);
        guard.last_index = idx;
        let msg_type = inbound_body_name(body.as_ref()).to_string();
        *guard.message_counts.entry(msg_type).or_insert(0) += 1;
    }

    match body {
        Some(InboundBody::Authenticated(auth)) => {
            let mut guard = state.lock().await;
            guard.auth_success = auth.success;
            guard.auth_response_wall_ns = Some(now);
            auth_notify.notify_waiters();
        }
        Some(InboundBody::BookUpdate(_)) => {
            let mut guard = state.lock().await;
            guard.first_book_update_wall_ns.get_or_insert(now);
            guard.last_book_update_wall_ns = Some(now);
        }
        Some(InboundBody::OrderFill(fill)) => {
            let mut guard = state.lock().await;
            if let Some(order) = guard.open_orders.get_mut(&fill.id) {
                order.remaining_qty = order.remaining_qty.saturating_sub(fill.qty);
                if order.remaining_qty == 0 && !order.is_market {
                    guard.open_orders.remove(&fill.id);
                }
            }
            if let Some(report) = guard.order_reports.get_mut(&fill.id) {
                report.response_wall_ns = Some(now);
                report.response_kind = Some("order_fill".to_string());
            }
        }
        Some(InboundBody::OrderRejected(rej)) => {
            let mut guard = state.lock().await;
            guard.open_orders.remove(&rej.id);
            if let Some(report) = guard.order_reports.get_mut(&rej.id) {
                report.response_wall_ns = Some(now);
                report.response_kind = Some("order_rejected".to_string());
            }
            guard
                .errors
                .push(format!("order_rejected {} {}", rej.id, rej.reason));
        }
        Some(InboundBody::CancelResponse(resp)) => {
            let mut guard = state.lock().await;
            let result = match resp.result {
                Some(manager::cancel_order_response::Result::Ok(_)) => "cancel_ok".to_string(),
                Some(manager::cancel_order_response::Result::Error(err)) => {
                    guard
                        .errors
                        .push(format!("cancel_error {} {}", resp.id, err));
                    format!("cancel_error:{err}")
                }
                None => "cancel_missing_result".to_string(),
            };
            if let Some(report) = guard.cancel_reports.get_mut(&resp.id) {
                report.response_wall_ns = Some(now);
                report.response_kind = Some(result);
            }
            guard.open_orders.remove(&resp.id);
        }
        Some(InboundBody::Error(err)) => {
            let mut guard = state.lock().await;
            guard.errors.push(format!("exchange_error {}", err.reason));
        }
        _ => {}
    }
}

async fn cleanup_open_orders(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    state: SharedState,
) -> Result<()> {
    let cleanup_ids = {
        let guard = state.lock().await;
        guard
            .open_orders
            .keys()
            .filter(|order_id| !guard.cancel_reports.contains_key(*order_id))
            .cloned()
            .collect::<Vec<_>>()
    };

    for order_id in cleanup_ids {
        tx.send(manager::ClientMessageToExchange {
            body: Some(OutboundBody::CancelOrder(manager::CancelOrderRequest {
                id: order_id,
            })),
        })
        .await
        .map_err(|_| anyhow!("failed to send cleanup cancel"))?;
    }

    Ok(())
}

async fn build_report(client_kind: &str, scenario: &str, state: &SharedState) -> BenchReport {
    let guard = state.lock().await;
    let mut orders: Vec<_> = guard.order_reports.values().cloned().collect();
    orders.sort_by(|a, b| a.order_ref.cmp(&b.order_ref));
    let mut cancels: Vec<_> = guard.cancel_reports.values().cloned().collect();
    cancels.sort_by(|a, b| a.order_ref.cmp(&b.order_ref));

    BenchReport {
        client_kind: client_kind.to_string(),
        scenario: scenario.to_string(),
        auth_success: guard.auth_success,
        auth_response_wall_ns: guard.auth_response_wall_ns,
        plan_start_wall_ns: guard.plan_start_wall_ns,
        plan_end_wall_ns: guard.plan_end_wall_ns,
        first_message_wall_ns: guard.first_message_wall_ns,
        last_message_wall_ns: guard.last_message_wall_ns,
        first_book_update_wall_ns: guard.first_book_update_wall_ns,
        last_book_update_wall_ns: guard.last_book_update_wall_ns,
        last_index: guard.last_index,
        message_counts: guard.message_counts.clone(),
        orders,
        cancels,
        errors: guard.errors.clone(),
    }
}

fn action_at_ms(action: &Action) -> u64 {
    match action {
        Action::Limit { at_ms, .. } => *at_ms,
        Action::Market { at_ms, .. } => *at_ms,
        Action::Cancel { at_ms, .. } => *at_ms,
    }
}

fn inbound_body_name(body: Option<&InboundBody>) -> &'static str {
    match body {
        Some(InboundBody::Authenticated(_)) => "authenticated",
        Some(InboundBody::Trade(_)) => "trade",
        Some(InboundBody::OrderFill(_)) => "order_fill",
        Some(InboundBody::OrderRejected(_)) => "order_rejected",
        Some(InboundBody::CancelResponse(_)) => "cancel_response",
        Some(InboundBody::SwapResponse(_)) => "swap_response",
        Some(InboundBody::BookSnapshot(_)) => "book_snapshot",
        Some(InboundBody::BookUpdate(_)) => "book_update",
        Some(InboundBody::PositionSnapshot(_)) => "position_snapshot",
        Some(InboundBody::NewsEvent(_)) => "news_event",
        Some(InboundBody::MarketResolved(_)) => "market_resolved",
        Some(InboundBody::SettlementPayout(_)) => "settlement_payout",
        Some(InboundBody::CashUpdate(_)) => "cash_update",
        Some(InboundBody::PositionUpdate(_)) => "position_update",
        Some(InboundBody::Error(_)) => "error",
        None => "empty",
    }
}

fn parse_side(raw: &str) -> Result<manager::new_order_request::Side> {
    match raw.to_ascii_lowercase().as_str() {
        "buy" => Ok(manager::new_order_request::Side::Buy),
        "sell" => Ok(manager::new_order_request::Side::Sell),
        _ => Err(anyhow!("side must be buy or sell")),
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
