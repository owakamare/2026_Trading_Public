use std::collections::HashMap;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, Context, Result};
use clap::Parser;
use tokio::io::{self, AsyncBufReadExt, BufReader};
use tokio::sync::{mpsc, Mutex};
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
#[command(name = "utc-native-client")]
#[command(about = "First-pass native Rust client for the UTC exchange")]
struct Cli {
    #[arg(long, env = "UTC_HOST")]
    host: String,
    #[arg(long, env = "UTC_USERNAME")]
    username: String,
    #[arg(long, env = "UTC_PASSWORD")]
    password: String,
}

#[derive(Debug, Clone)]
struct LocalOrder {
    symbol: String,
    side: i32,
    remaining_qty: u64,
    is_market: bool,
}

#[derive(Debug)]
struct ClientState {
    next_order_id: u64,
    open_orders: HashMap<String, LocalOrder>,
    positions: HashMap<String, i64>,
    cash: i64,
}

impl ClientState {
    fn new() -> Self {
        Self {
            next_order_id: current_epoch_millis(),
            open_orders: HashMap::new(),
            positions: HashMap::new(),
            cash: 0,
        }
    }

    fn reserve_order_id(&mut self) -> String {
        let id = self.next_order_id;
        self.next_order_id = self.next_order_id.saturating_add(1);
        id.to_string()
    }
}

type SharedState = Arc<Mutex<ClientState>>;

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
    let (tx, rx) = mpsc::channel::<manager::ClientMessageToExchange>(1024);
    let request_stream = ReceiverStream::new(rx);
    let response = client.start(Request::new(request_stream)).await?;
    let mut inbound = response.into_inner();

    send_auth(&tx, &cli.username, &cli.password).await?;
    println!("sent authenticate request as {}", cli.username);

    let state: SharedState = Arc::new(Mutex::new(ClientState::new()));
    let command_task = tokio::spawn(command_loop(tx.clone(), state.clone()));
    drop(tx);

    while let Some(msg) = inbound.message().await? {
        handle_incoming(msg, state.clone()).await;
    }

    command_task.abort();
    println!("exchange stream closed");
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
    let msg = manager::ClientMessageToExchange {
        body: Some(OutboundBody::Authenticate(auth)),
    };
    tx.send(msg)
        .await
        .map_err(|_| anyhow!("failed to send auth request"))?;
    Ok(())
}

async fn command_loop(
    tx: mpsc::Sender<manager::ClientMessageToExchange>,
    state: SharedState,
) -> Result<()> {
    print_help();
    let stdin = BufReader::new(io::stdin());
    let mut lines = stdin.lines();

    while let Some(line) = lines.next_line().await? {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let parts: Vec<&str> = line.split_whitespace().collect();
        let cmd = parts[0].to_ascii_lowercase();

        match cmd.as_str() {
            "help" => {
                print_help();
            }
            "limit" => {
                if parts.len() != 5 {
                    println!("usage: limit SYMBOL QTY buy|sell PX");
                    continue;
                }
                let symbol = parts[1].to_string();
                let qty = parse_u64(parts[2], "qty")?;
                let side = parse_side(parts[3])?;
                let px = parse_u64(parts[4], "px")?;

                place_order(&tx, &state, symbol, qty, side, Some(px)).await?;
            }
            "market" => {
                if parts.len() != 4 {
                    println!("usage: market SYMBOL QTY buy|sell");
                    continue;
                }
                let symbol = parts[1].to_string();
                let qty = parse_u64(parts[2], "qty")?;
                let side = parse_side(parts[3])?;
                place_order(&tx, &state, symbol, qty, side, None).await?;
            }
            "cancel" => {
                if parts.len() != 2 {
                    println!("usage: cancel ORDER_ID");
                    continue;
                }
                let msg = manager::ClientMessageToExchange {
                    body: Some(OutboundBody::CancelOrder(manager::CancelOrderRequest {
                        id: parts[1].to_string(),
                    })),
                };
                tx.send(msg)
                    .await
                    .map_err(|_| anyhow!("failed to send cancel request"))?;
                println!("sent cancel request order_id={}", parts[1]);
            }
            "swap" => {
                if parts.len() != 3 {
                    println!("usage: swap NAME QTY");
                    continue;
                }
                let qty = parse_u64(parts[2], "qty")?;
                let msg = manager::ClientMessageToExchange {
                    body: Some(OutboundBody::Swap(manager::SwapRequest {
                        name: parts[1].to_string(),
                        qty,
                    })),
                };
                tx.send(msg)
                    .await
                    .map_err(|_| anyhow!("failed to send swap request"))?;
                println!("sent swap request name={} qty={qty}", parts[1]);
            }
            "state" => {
                print_local_state(state.clone()).await;
            }
            "quit" | "exit" => {
                println!("closing command loop");
                break;
            }
            _ => {
                println!("unknown command: {cmd}");
                print_help();
            }
        }
    }

    Ok(())
}

async fn place_order(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    state: &SharedState,
    symbol: String,
    qty: u64,
    side: manager::new_order_request::Side,
    px: Option<u64>,
) -> Result<()> {
    let (order_id, side_i32) = {
        let mut st = state.lock().await;
        let order_id = st.reserve_order_id();
        let side_i32 = side as i32;
        st.open_orders.insert(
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

    let kind = if let Some(price) = px {
        NewOrderKind::Limit(manager::LimitOrder { qty, px: price })
    } else {
        NewOrderKind::Market(manager::MarketOrder { qty })
    };

    let req = manager::NewOrderRequest {
        symbol: symbol.clone(),
        id: order_id.clone(),
        side: side_i32,
        kind: Some(kind),
    };

    let send_result = tx
        .send(manager::ClientMessageToExchange {
            body: Some(OutboundBody::NewOrder(req)),
        })
        .await;

    if send_result.is_err() {
        let mut st = state.lock().await;
        st.open_orders.remove(&order_id);
        return Err(anyhow!("failed to send new order request"));
    }

    match px {
        Some(price) => println!(
            "sent limit order id={order_id} symbol={symbol} qty={qty} side={side:?} px={price}"
        ),
        None => println!("sent market order id={order_id} symbol={symbol} qty={qty} side={side:?}"),
    }
    Ok(())
}

async fn handle_incoming(msg: manager::ExchangeMessageToClient, state: SharedState) {
    let idx = msg.index;
    match msg.body {
        Some(InboundBody::Authenticated(auth)) => {
            println!("[{idx}] authenticated success={}", auth.success);
        }
        Some(InboundBody::Trade(trade)) => {
            println!(
                "[{idx}] trade symbol={} px={} qty={}",
                trade.symbol, trade.px, trade.qty
            );
        }
        Some(InboundBody::OrderFill(fill)) => {
            handle_fill(fill, state).await;
        }
        Some(InboundBody::OrderRejected(rej)) => {
            let mut st = state.lock().await;
            st.open_orders.remove(&rej.id);
            println!("[{idx}] order_rejected id={} reason={}", rej.id, rej.reason);
        }
        Some(InboundBody::CancelResponse(resp)) => {
            let mut st = state.lock().await;
            let result = match resp.result {
                Some(manager::cancel_order_response::Result::Ok(_)) => {
                    st.open_orders.remove(&resp.id);
                    "ok".to_string()
                }
                Some(manager::cancel_order_response::Result::Error(err)) => format!("error={err}"),
                None => "missing_result".to_string(),
            };
            println!("[{idx}] cancel_response id={} {}", resp.id, result);
        }
        Some(InboundBody::SwapResponse(resp)) => {
            let result = match resp.result {
                Some(manager::swap_response::Result::Ok(_)) => "ok".to_string(),
                Some(manager::swap_response::Result::Error(err)) => format!("error={err}"),
                None => "missing_result".to_string(),
            };
            println!(
                "[{idx}] swap_response name={} qty={} {}",
                resp.request.name, resp.request.qty, result
            );
        }
        Some(InboundBody::BookSnapshot(book)) => {
            println!(
                "[{idx}] book_snapshot symbol={} bids={} asks={}",
                book.symbol,
                book.bids.len(),
                book.asks.len()
            );
        }
        Some(InboundBody::BookUpdate(upd)) => {
            let side = manager::book_update::Side::try_from(upd.side)
                .map(|s| format!("{s:?}"))
                .unwrap_or_else(|_| format!("UNKNOWN({})", upd.side));
            println!(
                "[{idx}] book_update symbol={} side={} px={} dq={}",
                upd.symbol, side, upd.px, upd.dq
            );
        }
        Some(InboundBody::PositionSnapshot(pos)) => {
            let mut st = state.lock().await;
            st.cash = pos.cash;
            st.positions.clear();
            for p in pos.positions {
                st.positions.insert(p.symbol.clone(), p.position);
            }
            println!(
                "[{idx}] position_snapshot cash={} symbols={}",
                st.cash,
                st.positions.len()
            );
        }
        Some(InboundBody::NewsEvent(news)) => {
            handle_news(idx, news);
        }
        Some(InboundBody::MarketResolved(msg)) => {
            println!(
                "[{idx}] market_resolved market_id={} winner={} tick={}",
                msg.market_id, msg.winning_symbol, msg.tick
            );
        }
        Some(InboundBody::SettlementPayout(msg)) => {
            println!(
                "[{idx}] settlement_payout user={} market_id={} amount={} tick={}",
                msg.user, msg.market_id, msg.amount, msg.tick
            );
        }
        Some(InboundBody::CashUpdate(msg)) => {
            let mut st = state.lock().await;
            st.cash = msg.value;
            println!("[{idx}] cash_update user={} cash={}", msg.user, msg.value);
        }
        Some(InboundBody::PositionUpdate(msg)) => {
            let mut st = state.lock().await;
            st.positions.insert(msg.symbol.clone(), msg.value);
            println!(
                "[{idx}] position_update user={} symbol={} value={}",
                msg.user, msg.symbol, msg.value
            );
        }
        Some(InboundBody::Error(err)) => {
            println!("[{idx}] exchange_error reason={}", err.reason);
        }
        None => {
            println!("[{idx}] message with empty body");
        }
    }
}

async fn handle_fill(fill: manager::OrderFillMessage, state: SharedState) {
    let mut st = state.lock().await;
    let mut side_sign = 0_i64;
    let mut symbol = "UNKNOWN".to_string();
    let mut keep_order = false;

    if let Some(order) = st.open_orders.get_mut(&fill.id) {
        symbol = order.symbol.clone();
        side_sign = if order.side == manager::new_order_request::Side::Buy as i32 {
            1
        } else {
            -1
        };
        order.remaining_qty = order.remaining_qty.saturating_sub(fill.qty);
        keep_order = order.is_market || order.remaining_qty > 0;
    }

    if side_sign != 0 {
        let entry = st.positions.entry(symbol.clone()).or_insert(0);
        *entry += side_sign * fill.qty as i64;
        st.cash -= side_sign * (fill.qty as i64) * (fill.px as i64);
    }

    if !keep_order {
        st.open_orders.remove(&fill.id);
    }

    println!(
        "order_fill id={} symbol={} qty={} px={} cash={} open_orders={}",
        fill.id,
        symbol,
        fill.qty,
        fill.px,
        st.cash,
        st.open_orders.len()
    );
}

fn handle_news(index: u64, news: manager::NewsEvent) {
    let symbol = news.symbol.unwrap_or_else(|| "N/A".to_string());
    match news.data {
        Some(manager::news_event::Data::Structured(s)) => match s.subtype {
            Some(manager::structured_news::Subtype::Earnings(e)) => {
                println!(
                    "[{index}] news structured earnings symbol={} asset={} value={}",
                    symbol, e.asset, e.value
                );
            }
            Some(manager::structured_news::Subtype::Petition(p)) => {
                println!(
                    "[{index}] news structured petition symbol={} asset={} new_signatures={} cumulative={}",
                    symbol, p.asset, p.new_signatures, p.cumulative
                );
            }
            Some(manager::structured_news::Subtype::CpiPrint(cpi)) => {
                println!(
                    "[{index}] news structured cpi symbol={} forecast={} actual={}",
                    symbol, cpi.forecast, cpi.actual
                );
            }
            None => {
                println!("[{index}] news structured symbol={} subtype=none", symbol);
            }
        },
        Some(manager::news_event::Data::Unstructured(u)) => {
            println!(
                "[{index}] news unstructured symbol={} type={} content={}",
                symbol, u.message_type, u.content
            );
        }
        None => {
            println!("[{index}] news symbol={} data=none", symbol);
        }
    }
}

async fn print_local_state(state: SharedState) {
    let st = state.lock().await;
    println!(
        "local_state cash={} positions={} open_orders={}",
        st.cash,
        st.positions.len(),
        st.open_orders.len()
    );
    for (symbol, pos) in &st.positions {
        if *pos != 0 {
            println!("  position {}={}", symbol, pos);
        }
    }
    for (id, order) in &st.open_orders {
        let side = if order.side == manager::new_order_request::Side::Buy as i32 {
            "buy"
        } else {
            "sell"
        };
        println!(
            "  open_order id={} symbol={} side={} remaining_qty={} market={}",
            id, order.symbol, side, order.remaining_qty, order.is_market
        );
    }
}

fn parse_u64(raw: &str, field: &str) -> Result<u64> {
    raw.parse::<u64>()
        .with_context(|| format!("invalid {field}: {raw}"))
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

fn current_epoch_millis() -> u64 {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    now.as_millis() as u64
}

fn print_help() {
    println!("commands:");
    println!("  help");
    println!("  limit SYMBOL QTY buy|sell PX");
    println!("  market SYMBOL QTY buy|sell");
    println!("  cancel ORDER_ID");
    println!("  swap NAME QTY");
    println!("  state");
    println!("  quit");
}
