use std::collections::{HashMap, VecDeque};
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, Context, Result};
use clap::Parser;
use humantime::format_rfc3339_millis;
use serde_json::{json, Value};
use tokio::sync::{mpsc, Mutex, Notify};
use tokio::time::sleep;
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

const SWAP_FEE_TICKS: f64 = 5.0;
const SYMBOLS: [&str; 4] = ["A", "B", "C", "ETF"];
const COMPONENTS: [&str; 3] = ["A", "B", "C"];

#[derive(Parser, Debug, Clone)]
#[command(name = "old-etf-swap-arb")]
#[command(about = "Rust port of the legacy ETF swap arbitrage bot")]
struct Cli {
    #[arg(long, default_value = ".env")]
    env_file: PathBuf,
    #[arg(long, env = "UTC_HOST")]
    host: Option<String>,
    #[arg(long, env = "UTC_USERNAME")]
    username: Option<String>,
    #[arg(long, env = "UTC_PASSWORD")]
    password: Option<String>,
    #[arg(long, default_value = "logs/etf-swap-arb-rust")]
    log_dir: PathBuf,
    #[arg(long, default_value_t = 0.0)]
    duration: f64,
    #[arg(long, default_value_t = false)]
    dry_run: bool,

    #[arg(long, default_value_t = 2.0)]
    min_arb_profit: f64,
    #[arg(long, default_value_t = 10)]
    max_arb_size: u64,
    #[arg(long, default_value_t = 10)]
    max_leg_spread: u64,
    #[arg(long, default_value_t = 1.0)]
    max_component_age_seconds: f64,

    #[arg(long, default_value_t = false)]
    use_limit_orders: bool,
    #[arg(long, default_value_t = 0)]
    marketable_limit_improve_ticks: u64,
    #[arg(long, default_value_t = 0.10)]
    post_legs_settle_seconds: f64,
    #[arg(long, default_value_t = false)]
    allow_new_arb_with_open_orders: bool,

    #[arg(long, default_value_t = 0.25)]
    check_interval_seconds: f64,
    #[arg(long, default_value_t = 0.50)]
    cooldown_after_arb_seconds: f64,
    #[arg(long, default_value_t = 5.0)]
    status_interval_seconds: f64,

    #[arg(long, default_value_t = 2.0)]
    flatten_on_news_seconds: f64,
    #[arg(long, default_value_t = false)]
    no_flatten_on_resolution: bool,

    #[arg(long, default_value_t = 25)]
    max_net_etf: i64,
    #[arg(long, default_value_t = 25)]
    max_net_stock: i64,
}

#[derive(Debug, Clone)]
struct BotConfig {
    min_arb_profit: f64,
    max_arb_size: u64,
    max_leg_spread: u64,
    max_component_age_seconds: f64,
    use_market_orders: bool,
    marketable_limit_improve_ticks: u64,
    post_legs_settle_seconds: f64,
    allow_new_arb_with_open_orders: bool,
    check_interval_seconds: f64,
    cooldown_after_arb_seconds: f64,
    status_interval_seconds: f64,
    flatten_on_news_seconds: f64,
    flatten_on_resolution: bool,
    max_net_etf: i64,
    max_net_stock: i64,
}

impl From<&Cli> for BotConfig {
    fn from(cli: &Cli) -> Self {
        Self {
            min_arb_profit: cli.min_arb_profit,
            max_arb_size: cli.max_arb_size,
            max_leg_spread: cli.max_leg_spread,
            max_component_age_seconds: cli.max_component_age_seconds,
            use_market_orders: !cli.use_limit_orders,
            marketable_limit_improve_ticks: cli.marketable_limit_improve_ticks,
            post_legs_settle_seconds: cli.post_legs_settle_seconds,
            allow_new_arb_with_open_orders: cli.allow_new_arb_with_open_orders,
            check_interval_seconds: cli.check_interval_seconds,
            cooldown_after_arb_seconds: cli.cooldown_after_arb_seconds,
            status_interval_seconds: cli.status_interval_seconds,
            flatten_on_news_seconds: cli.flatten_on_news_seconds,
            flatten_on_resolution: !cli.no_flatten_on_resolution,
            max_net_etf: cli.max_net_etf,
            max_net_stock: cli.max_net_stock,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TradeSide {
    Buy,
    Sell,
}

impl TradeSide {
    fn as_proto(self) -> i32 {
        match self {
            Self::Buy => manager::new_order_request::Side::Buy as i32,
            Self::Sell => manager::new_order_request::Side::Sell as i32,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::Buy => "buy",
            Self::Sell => "sell",
        }
    }
}

#[derive(Debug, Clone)]
struct LocalOrder {
    remaining_qty: u64,
}

#[derive(Debug, Clone)]
struct PendingSwap {
    name: String,
    qty: u64,
}

#[derive(Debug, Clone, Default)]
struct OrderBook {
    bids: HashMap<u64, i64>,
    asks: HashMap<u64, i64>,
}

#[derive(Debug, Clone, Default, PartialEq)]
struct TopOfBook {
    bid: Option<u64>,
    bid_qty: Option<u64>,
    ask: Option<u64>,
    ask_qty: Option<u64>,
    mid: Option<f64>,
}

#[derive(Debug, Clone)]
struct TradePrint {
    price: u64,
}

#[derive(Debug, Clone)]
struct ArbCandidate {
    direction: &'static str,
    estimated_profit_ticks_per_unit: f64,
    qty: u64,
    swap_name: &'static str,
    legs: Vec<ArbLeg>,
}

#[derive(Debug, Clone)]
struct ArbLeg {
    symbol: &'static str,
    side: TradeSide,
}

#[derive(Debug)]
struct BotState {
    next_order_id: u64,
    auth_seen: bool,
    auth_ok: bool,
    last_index: u64,
    cash: i64,
    positions: HashMap<String, i64>,
    order_books: HashMap<String, OrderBook>,
    tob: HashMap<String, TopOfBook>,
    mid_update_time: HashMap<String, Instant>,
    last_trade: HashMap<String, TradePrint>,
    open_orders: HashMap<String, LocalOrder>,
    pending_swaps: VecDeque<PendingSwap>,
    shutting_down: bool,
    market_resolved: bool,
    arb_in_flight: bool,
    last_arb_time: Instant,
    suspend_until: Instant,
    arb_count: u64,
    arb_buy_count: u64,
    arb_sell_count: u64,
    total_estimated_arb_ticks: f64,
}

impl BotState {
    fn new() -> Self {
        let now = Instant::now();
        let mut positions = HashMap::new();
        let mut order_books = HashMap::new();
        let mut tob = HashMap::new();
        let mut mid_update_time = HashMap::new();
        for symbol in SYMBOLS {
            positions.insert(symbol.to_string(), 0);
            order_books.insert(symbol.to_string(), OrderBook::default());
            tob.insert(symbol.to_string(), TopOfBook::default());
            mid_update_time.insert(symbol.to_string(), now - Duration::from_secs(3600));
        }
        Self {
            next_order_id: current_epoch_millis(),
            auth_seen: false,
            auth_ok: false,
            last_index: 0,
            cash: 0,
            positions,
            order_books,
            tob,
            mid_update_time,
            last_trade: HashMap::new(),
            open_orders: HashMap::new(),
            pending_swaps: VecDeque::new(),
            shutting_down: false,
            market_resolved: false,
            arb_in_flight: false,
            last_arb_time: now - Duration::from_secs(3600),
            suspend_until: now - Duration::from_secs(3600),
            arb_count: 0,
            arb_buy_count: 0,
            arb_sell_count: 0,
            total_estimated_arb_ticks: 0.0,
        }
    }

    fn reserve_order_id(&mut self) -> String {
        let id = self.next_order_id;
        self.next_order_id = self.next_order_id.saturating_add(1);
        id.to_string()
    }

    fn ensure_symbol(&mut self, symbol: &str) {
        self.positions.entry(symbol.to_string()).or_insert(0);
        self.order_books
            .entry(symbol.to_string())
            .or_insert_with(OrderBook::default);
        self.tob
            .entry(symbol.to_string())
            .or_insert_with(TopOfBook::default);
        self.mid_update_time
            .entry(symbol.to_string())
            .or_insert_with(|| Instant::now() - Duration::from_secs(3600));
    }
}

type SharedState = Arc<Mutex<BotState>>;

#[derive(Clone)]
struct AppContext {
    tx: mpsc::Sender<manager::ClientMessageToExchange>,
    state: SharedState,
    artifacts: Arc<RunArtifacts>,
    config: BotConfig,
    dry_run: bool,
    position_notify: Arc<Notify>,
    shutdown_notify: Arc<Notify>,
}

struct RunArtifacts {
    strategy_log: StdMutex<File>,
    events_log: StdMutex<File>,
}

impl RunArtifacts {
    fn new(log_dir: &Path) -> Result<Self> {
        fs::create_dir_all(log_dir)?;
        let strategy_log = OpenOptions::new()
            .create(true)
            .append(true)
            .open(log_dir.join("strategy.log"))?;
        let events_log = OpenOptions::new()
            .create(true)
            .append(true)
            .open(log_dir.join("events.jsonl"))?;
        Ok(Self {
            strategy_log: StdMutex::new(strategy_log),
            events_log: StdMutex::new(events_log),
        })
    }

    fn write_run_metadata(&self, log_dir: &Path, cli: &Cli, args: &[String]) -> Result<()> {
        let payload = json!({
            "created_at_utc": now_rfc3339(),
            "cwd": std::env::current_dir()?.display().to_string(),
            "argv": redact_argv(args),
            "args": {
                "env_file": cli.env_file.display().to_string(),
                "host": cli.host,
                "username": cli.username,
                "password": if cli.password.is_some() { Some("***REDACTED***") } else { None::<&str> },
                "log_dir": cli.log_dir.display().to_string(),
                "duration": cli.duration,
                "dry_run": cli.dry_run,
                "min_arb_profit": cli.min_arb_profit,
                "max_arb_size": cli.max_arb_size,
                "max_leg_spread": cli.max_leg_spread,
                "max_component_age_seconds": cli.max_component_age_seconds,
                "use_limit_orders": cli.use_limit_orders,
                "marketable_limit_improve_ticks": cli.marketable_limit_improve_ticks,
                "post_legs_settle_seconds": cli.post_legs_settle_seconds,
                "allow_new_arb_with_open_orders": cli.allow_new_arb_with_open_orders,
                "check_interval_seconds": cli.check_interval_seconds,
                "cooldown_after_arb_seconds": cli.cooldown_after_arb_seconds,
                "status_interval_seconds": cli.status_interval_seconds,
                "flatten_on_news_seconds": cli.flatten_on_news_seconds,
                "no_flatten_on_resolution": cli.no_flatten_on_resolution,
                "max_net_etf": cli.max_net_etf,
                "max_net_stock": cli.max_net_stock,
            },
        });
        fs::write(
            log_dir.join("run_params.json"),
            serde_json::to_string_pretty(&payload)? + "\n",
        )?;
        Ok(())
    }

    fn log(&self, level: &str, message: impl AsRef<str>) {
        let line = format!("{} {} | {}", now_rfc3339(), level, message.as_ref());
        println!("{line}");
        if let Ok(mut file) = self.strategy_log.lock() {
            let _ = writeln!(file, "{line}");
        }
    }

    fn info(&self, message: impl AsRef<str>) {
        self.log("INFO", message);
    }

    fn warn(&self, message: impl AsRef<str>) {
        self.log("WARN", message);
    }

    fn event(&self, event: &str, payload: Value) {
        let mut record = serde_json::Map::new();
        record.insert("wall_time".to_string(), json!(now_rfc3339()));
        record.insert("event".to_string(), json!(event));
        if let Value::Object(obj) = payload {
            for (key, value) in obj {
                record.insert(key, value);
            }
        }
        if let Ok(mut file) = self.events_log.lock() {
            let _ = writeln!(file, "{}", Value::Object(record));
        }
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let mut cli = Cli::parse();
    let env = load_env_file(&cli.env_file);
    cli.host = cli.host.or_else(|| env.get("UTC_HOST").cloned());
    cli.username = cli.username.or_else(|| env.get("UTC_USERNAME").cloned());
    cli.password = cli.password.or_else(|| env.get("UTC_PASSWORD").cloned());

    let host = cli
        .host
        .clone()
        .ok_or_else(|| anyhow!("missing host; pass --host or set UTC_HOST"))?;
    let username = cli
        .username
        .clone()
        .ok_or_else(|| anyhow!("missing username; pass --username or set UTC_USERNAME"))?;
    let password = cli
        .password
        .clone()
        .ok_or_else(|| anyhow!("missing password; pass --password or set UTC_PASSWORD"))?;

    let artifacts = Arc::new(RunArtifacts::new(&cli.log_dir)?);
    artifacts.write_run_metadata(&cli.log_dir, &cli, &std::env::args().collect::<Vec<_>>())?;
    artifacts.info(format!(
        "starting old ETF swap arb rust bot log_dir={} dry_run={}",
        cli.log_dir.display(),
        cli.dry_run
    ));

    let config = BotConfig::from(&cli);
    let endpoint = normalize_host(&host);
    let channel = Channel::from_shared(endpoint.clone())
        .context("invalid host URI")?
        .connect()
        .await
        .with_context(|| format!("failed to connect to {endpoint}"))?;

    let mut client = ClientClient::new(channel);
    let (tx, rx) = mpsc::channel::<manager::ClientMessageToExchange>(4096);
    let request_stream = ReceiverStream::new(rx);
    let response = client.start(Request::new(request_stream)).await?;
    let inbound = response.into_inner();

    let state = Arc::new(Mutex::new(BotState::new()));
    let auth_notify = Arc::new(Notify::new());
    let position_notify = Arc::new(Notify::new());
    let shutdown_notify = Arc::new(Notify::new());

    let ctx = AppContext {
        tx: tx.clone(),
        state: state.clone(),
        artifacts: artifacts.clone(),
        config,
        dry_run: cli.dry_run,
        position_notify: position_notify.clone(),
        shutdown_notify: shutdown_notify.clone(),
    };

    send_auth(&tx, &username, &password).await?;
    artifacts.info(format!("sent authenticate request as {username}"));

    let receive_ctx = ctx.clone();
    let receive_auth = auth_notify.clone();
    let receive_task = tokio::spawn(async move {
        if let Err(err) = receive_loop(inbound, receive_ctx, receive_auth).await {
            eprintln!("receive_loop_error: {err:#}");
        }
    });

    tokio::time::timeout(Duration::from_secs(10), auth_notify.notified())
        .await
        .context("timed out waiting for authentication")?;

    {
        let guard = state.lock().await;
        if !guard.auth_ok {
            return Err(anyhow!("bot failed to authenticate"));
        }
    }

    artifacts.info(format!(
        "connected dry_run={} min_arb={:.2} max_arb_size={} max_leg_spread={}",
        cli.dry_run, ctx.config.min_arb_profit, ctx.config.max_arb_size, ctx.config.max_leg_spread
    ));

    let arb_ctx = ctx.clone();
    let arb_task = tokio::spawn(async move {
        arb_loop(arb_ctx).await;
    });

    let status_ctx = ctx.clone();
    let status_task = tokio::spawn(async move {
        status_loop(status_ctx).await;
    });

    let duration_sleep = async {
        if cli.duration > 0.0 {
            sleep(Duration::from_secs_f64(cli.duration)).await;
        } else {
            std::future::pending::<()>().await;
        }
    };

    tokio::select! {
        _ = tokio::signal::ctrl_c() => {
            artifacts.warn("received ctrl-c; shutting down");
        }
        _ = duration_sleep => {
            artifacts.info("duration elapsed; shutting down");
        }
        _ = shutdown_notify.notified() => {
            artifacts.warn("stream requested shutdown");
        }
    }

    {
        let mut guard = state.lock().await;
        guard.shutting_down = true;
    }

    arb_task.abort();
    status_task.abort();
    let _ = shutdown(&ctx).await;
    receive_task.abort();

    {
        let guard = state.lock().await;
        artifacts.info(format!(
            "final arbs={} buy={} sell={} est_total_ticks={:.2}",
            guard.arb_count,
            guard.arb_buy_count,
            guard.arb_sell_count,
            guard.total_estimated_arb_ticks
        ));
    }

    Ok(())
}

async fn receive_loop(
    mut inbound: tonic::Streaming<manager::ExchangeMessageToClient>,
    ctx: AppContext,
    auth_notify: Arc<Notify>,
) -> Result<()> {
    while let Some(msg) = inbound.message().await? {
        handle_incoming(msg, &ctx, &auth_notify).await?;
    }
    ctx.artifacts.warn("exchange stream closed");
    ctx.artifacts.event("stream_eof", json!({}));
    ctx.shutdown_notify.notify_waiters();
    Ok(())
}

async fn handle_incoming(
    msg: manager::ExchangeMessageToClient,
    ctx: &AppContext,
    auth_notify: &Arc<Notify>,
) -> Result<()> {
    let index = msg.index;
    {
        let mut guard = ctx.state.lock().await;
        guard.last_index = index;
    }

    match msg.body {
        Some(InboundBody::Authenticated(auth)) => {
            {
                let mut guard = ctx.state.lock().await;
                guard.auth_seen = true;
                guard.auth_ok = auth.success;
            }
            ctx.artifacts
                .event("authenticated", json!({ "success": auth.success }));
            auth_notify.notify_waiters();
        }
        Some(InboundBody::Trade(trade)) => {
            {
                let mut guard = ctx.state.lock().await;
                guard.ensure_symbol(&trade.symbol);
                guard
                    .last_trade
                    .insert(trade.symbol.clone(), TradePrint { price: trade.px });
            }
            ctx.artifacts.event(
                "trade",
                json!({ "symbol": trade.symbol, "price": trade.px, "qty": trade.qty }),
            );
        }
        Some(InboundBody::OrderFill(fill)) => {
            handle_fill(&fill, ctx).await;
        }
        Some(InboundBody::OrderRejected(rej)) => {
            {
                let mut guard = ctx.state.lock().await;
                guard.open_orders.remove(&rej.id);
            }
            ctx.artifacts.event(
                "order_rejected",
                json!({ "order_id": rej.id, "reason": rej.reason }),
            );
            ctx.artifacts.warn(format!(
                "order_rejected id={} reason={}",
                rej.id, rej.reason
            ));
        }
        Some(InboundBody::CancelResponse(resp)) => {
            let success = matches!(
                resp.result,
                Some(manager::cancel_order_response::Result::Ok(_))
            );
            let error = match resp.result {
                Some(manager::cancel_order_response::Result::Error(err)) => Some(err),
                _ => None,
            };
            if success {
                let mut guard = ctx.state.lock().await;
                guard.open_orders.remove(&resp.id);
            }
            ctx.artifacts.event(
                "cancel_response",
                json!({
                    "order_id": resp.id,
                    "success": success,
                    "error": error,
                }),
            );
        }
        Some(InboundBody::SwapResponse(resp)) => {
            let success = matches!(resp.result, Some(manager::swap_response::Result::Ok(_)));
            let error = match resp.result {
                Some(manager::swap_response::Result::Error(err)) => Some(err),
                _ => None,
            };
            let matched_pending = {
                let mut guard = ctx.state.lock().await;
                remove_pending_swap(&mut guard, &resp.request.name, resp.request.qty)
            };
            if !matched_pending {
                ctx.artifacts.warn(format!(
                    "swap_response_unmatched swap={} qty={} success={}",
                    resp.request.name, resp.request.qty, success
                ));
            }
            if success {
                apply_swap_locally(
                    &ctx.state,
                    &resp.request.name,
                    resp.request.qty as i64,
                    &ctx.artifacts,
                )
                .await;
            }
            ctx.position_notify.notify_waiters();
            let positions = current_positions_snapshot(&ctx.state).await;
            ctx.artifacts.event(
                "swap_response",
                json!({
                    "swap": resp.request.name,
                    "qty": resp.request.qty,
                    "success": success,
                    "error": error,
                    "positions": positions,
                }),
            );
        }
        Some(InboundBody::BookSnapshot(book)) => {
            let maybe_event = {
                let mut guard = ctx.state.lock().await;
                guard.ensure_symbol(&book.symbol);
                let order_book = guard
                    .order_books
                    .get_mut(&book.symbol)
                    .expect("book exists");
                order_book.bids = book
                    .bids
                    .iter()
                    .map(|level| (level.px, level.qty as i64))
                    .collect();
                order_book.asks = book
                    .asks
                    .iter()
                    .map(|level| (level.px, level.qty as i64))
                    .collect();
                let new_tob = top_of_book(order_book);
                let old_tob = guard.tob.insert(book.symbol.clone(), new_tob.clone());
                guard
                    .mid_update_time
                    .insert(book.symbol.clone(), Instant::now());
                build_top_event(&book.symbol, old_tob.as_ref(), &new_tob)
            };
            if let Some(event) = maybe_event {
                ctx.artifacts.event("top_of_book", event);
            }
        }
        Some(InboundBody::BookUpdate(update)) => {
            let maybe_event = {
                let mut guard = ctx.state.lock().await;
                guard.ensure_symbol(&update.symbol);
                let order_book = guard
                    .order_books
                    .get_mut(&update.symbol)
                    .expect("book exists");
                let levels = if update.side == manager::book_update::Side::Buy as i32 {
                    &mut order_book.bids
                } else {
                    &mut order_book.asks
                };
                let next_qty = levels.get(&update.px).copied().unwrap_or(0) + update.dq;
                if next_qty <= 0 {
                    levels.remove(&update.px);
                } else {
                    levels.insert(update.px, next_qty);
                }
                let new_tob = top_of_book(order_book);
                let old_tob = guard.tob.insert(update.symbol.clone(), new_tob.clone());
                guard
                    .mid_update_time
                    .insert(update.symbol.clone(), Instant::now());
                build_top_event(&update.symbol, old_tob.as_ref(), &new_tob)
            };
            if let Some(event) = maybe_event {
                ctx.artifacts.event("top_of_book", event);
            }
        }
        Some(InboundBody::PositionSnapshot(snapshot)) => {
            let positions = {
                let mut guard = ctx.state.lock().await;
                guard.cash = snapshot.cash;
                for position in snapshot.positions {
                    guard.ensure_symbol(&position.symbol);
                    guard.positions.insert(position.symbol, position.position);
                }
                current_positions_value(&guard)
            };
            ctx.artifacts
                .event("position_snapshot", json!({ "positions": positions }));
            ctx.position_notify.notify_waiters();
        }
        Some(InboundBody::NewsEvent(news)) => {
            let (payload, should_suspend) = news_payload_and_suspend(&news);
            if should_suspend {
                let mut guard = ctx.state.lock().await;
                let new_until =
                    Instant::now() + Duration::from_secs_f64(ctx.config.flatten_on_news_seconds);
                if new_until > guard.suspend_until {
                    guard.suspend_until = new_until;
                }
            }
            ctx.artifacts.event("news", payload);
        }
        Some(InboundBody::MarketResolved(msg)) => {
            {
                let mut guard = ctx.state.lock().await;
                guard.market_resolved = true;
            }
            ctx.artifacts.event(
                "market_resolved",
                json!({
                    "market_id": msg.market_id,
                    "winning_symbol": msg.winning_symbol,
                    "tick": msg.tick,
                }),
            );
            ctx.artifacts.warn(format!(
                "market_resolved market_id={} winner={} tick={}",
                msg.market_id, msg.winning_symbol, msg.tick
            ));
            if ctx.config.flatten_on_resolution && !ctx.dry_run {
                let _ = flatten_all_positions(ctx).await;
            }
        }
        Some(InboundBody::SettlementPayout(msg)) => {
            ctx.artifacts.event(
                "settlement_payout",
                json!({
                    "user": msg.user,
                    "market_id": msg.market_id,
                    "amount": msg.amount,
                    "tick": msg.tick,
                }),
            );
        }
        Some(InboundBody::CashUpdate(msg)) => {
            let positions = {
                let mut guard = ctx.state.lock().await;
                guard.cash = msg.value;
                current_positions_value(&guard)
            };
            ctx.artifacts.event(
                "cash_update",
                json!({
                    "cash": msg.value,
                    "positions": positions,
                }),
            );
        }
        Some(InboundBody::PositionUpdate(msg)) => {
            let positions = {
                let mut guard = ctx.state.lock().await;
                guard.ensure_symbol(&msg.symbol);
                guard.positions.insert(msg.symbol.clone(), msg.value);
                current_positions_value(&guard)
            };
            ctx.artifacts.event(
                "position_update",
                json!({
                    "symbol": msg.symbol,
                    "value": msg.value,
                    "positions": positions,
                }),
            );
            ctx.position_notify.notify_waiters();
        }
        Some(InboundBody::Error(err)) => {
            ctx.artifacts
                .event("exchange_error", json!({ "reason": err.reason }));
            ctx.artifacts
                .warn(format!("exchange_error reason={}", err.reason));
        }
        None => {}
    }

    Ok(())
}

async fn handle_fill(fill: &manager::OrderFillMessage, ctx: &AppContext) {
    let positions = current_positions_snapshot(&ctx.state).await;
    {
        let mut guard = ctx.state.lock().await;
        let mut should_remove = false;
        if let Some(order) = guard.open_orders.get_mut(&fill.id) {
            order.remaining_qty = order.remaining_qty.saturating_sub(fill.qty);
            should_remove = order.remaining_qty == 0;
        }
        if should_remove {
            guard.open_orders.remove(&fill.id);
        }
    }
    ctx.artifacts.event(
        "order_fill",
        json!({
            "order_id": fill.id,
            "qty": fill.qty,
            "price": fill.px,
            "positions": positions,
        }),
    );
    ctx.artifacts.info(format!(
        "fill order_id={} qty={} px={}",
        fill.id, fill.qty, fill.px
    ));
    ctx.position_notify.notify_waiters();
}

async fn apply_swap_locally(
    state: &SharedState,
    swap_name: &str,
    qty: i64,
    artifacts: &Arc<RunArtifacts>,
) {
    let mut guard = state.lock().await;
    match swap_name {
        "toETF" => {
            for symbol in COMPONENTS {
                let entry = guard.positions.entry(symbol.to_string()).or_insert(0);
                *entry -= qty;
            }
            *guard.positions.entry("ETF".to_string()).or_insert(0) += qty;
            guard.cash -= 5;
        }
        "fromETF" => {
            *guard.positions.entry("ETF".to_string()).or_insert(0) -= qty;
            for symbol in COMPONENTS {
                let entry = guard.positions.entry(symbol.to_string()).or_insert(0);
                *entry += qty;
            }
            guard.cash -= 5;
        }
        other => {
            artifacts.warn(format!(
                "swap_response success for unknown swap={} qty={}; local positions may be stale",
                other, qty
            ));
        }
    }
}

async fn arb_loop(ctx: AppContext) {
    let interval = Duration::from_secs_f64(ctx.config.check_interval_seconds);
    loop {
        {
            let guard = ctx.state.lock().await;
            if guard.shutting_down {
                break;
            }
        }
        let _ = check_and_execute(&ctx).await;
        sleep(interval).await;
    }
}

async fn check_and_execute(ctx: &AppContext) -> Result<()> {
    let now = Instant::now();
    let arb = {
        let guard = ctx.state.lock().await;
        if guard.shutting_down || guard.market_resolved || guard.arb_in_flight {
            return Ok(());
        }
        if now < guard.suspend_until {
            return Ok(());
        }
        if now.duration_since(guard.last_arb_time).as_secs_f64()
            < ctx.config.cooldown_after_arb_seconds
        {
            return Ok(());
        }
        if !ctx.config.allow_new_arb_with_open_orders && !guard.open_orders.is_empty() {
            return Ok(());
        }
        if !guard.pending_swaps.is_empty() {
            return Ok(());
        }
        compute_arb(&guard, &ctx.config)
    };

    if let Some(candidate) = arb {
        execute_arb(ctx, candidate).await?;
    }
    Ok(())
}

async fn execute_arb(ctx: &AppContext, arb: ArbCandidate) -> Result<()> {
    {
        let mut guard = ctx.state.lock().await;
        if guard.arb_in_flight {
            return Ok(());
        }
        guard.arb_in_flight = true;
    }

    let direction = arb.direction;
    let qty = arb.qty;
    let edge = arb.estimated_profit_ticks_per_unit;
    ctx.artifacts.info(format!(
        "arb_start direction={} qty={} est_edge_ticks={:.2}",
        direction, qty, edge
    ));

    let result = async {
        if ctx.dry_run {
            let mut guard = ctx.state.lock().await;
            guard.arb_count += 1;
            guard.total_estimated_arb_ticks += edge * qty as f64;
            if direction == "buy_etf" {
                guard.arb_buy_count += 1;
            } else {
                guard.arb_sell_count += 1;
            }
            ctx.artifacts.info(format!(
                "arb_dry_run count={} side={} est_ticks={:.2} total_est_ticks={:.2}",
                guard.arb_count,
                direction,
                edge * qty as f64,
                guard.total_estimated_arb_ticks
            ));
            return Ok(());
        }

        for leg in &arb.legs {
            let order_id = place_leg(ctx, leg.symbol, leg.side, qty).await?;
            ctx.artifacts.info(format!(
                "leg_submit order_id={:?} symbol={} side={} qty={} style={}",
                order_id,
                leg.symbol,
                leg.side.as_str(),
                qty,
                if ctx.config.use_market_orders {
                    "market"
                } else {
                    "marketable_limit"
                }
            ));
        }

        let stream_start = Instant::now();
        let swapped_total = stream_swaps_until_done(ctx, direction, arb.swap_name, qty).await?;
        let stream_wait_ms = stream_start.elapsed().as_millis();
        cancel_open_orders_if_any(ctx, "post_swap_stream").await?;

        if swapped_total <= 0 {
            let positions = current_positions_snapshot(&ctx.state).await;
            ctx.artifacts.warn(format!(
                "swap_skipped direction={} reason=insufficient_position_for_clean_swap wait_ms={} pos={}",
                direction,
                stream_wait_ms,
                Value::Object(positions.into_iter().collect())
            ));
            return Ok(());
        }
        if swapped_total < qty {
            ctx.artifacts.warn(format!(
                "swap_stream_partial direction={} swap={} swapped_total={} planned_qty={} wait_ms={}",
                direction, arb.swap_name, swapped_total, qty, stream_wait_ms
            ));
        } else {
            ctx.artifacts.info(format!(
                "swap_stream_complete direction={} swap={} swapped_total={} planned_qty={} wait_ms={}",
                direction, arb.swap_name, swapped_total, qty, stream_wait_ms
            ));
        }
        {
            let mut guard = ctx.state.lock().await;
            guard.arb_count += 1;
            guard.total_estimated_arb_ticks += edge * swapped_total as f64;
            if direction == "buy_etf" {
                guard.arb_buy_count += 1;
            } else {
                guard.arb_sell_count += 1;
            }
            ctx.artifacts.info(format!(
                "arb_executed count={} direction={} swap={} swap_qty={} est_ticks={:.2} total_est_ticks={:.2}",
                guard.arb_count,
                direction,
                arb.swap_name,
                swapped_total,
                edge * swapped_total as f64,
                guard.total_estimated_arb_ticks,
            ));
        }

        Ok(())
    }
    .await;

    {
        let mut guard = ctx.state.lock().await;
        guard.last_arb_time = Instant::now();
        guard.arb_in_flight = false;
    }

    result
}

async fn stream_swaps_until_done(
    ctx: &AppContext,
    direction: &str,
    swap_name: &str,
    planned_qty: u64,
) -> Result<u64> {
    let timeout = Duration::from_secs_f64(ctx.config.post_legs_settle_seconds.max(0.0));
    let start = Instant::now();
    let mut swapped_total = 0_u64;

    loop {
        if swapped_total >= planned_qty {
            return Ok(swapped_total);
        }

        let position_changed = ctx.position_notify.notified();
        let available_qty = {
            let guard = ctx.state.lock().await;
            let clean_qty = derive_swap_qty(&guard, direction);
            let pending_qty = pending_swap_qty_for(&guard, swap_name);
            clean_qty
                .saturating_sub(pending_qty)
                .min(planned_qty.saturating_sub(swapped_total))
        };
        if available_qty > 0 {
            submit_tracked_swap(ctx, swap_name, available_qty).await?;
            swapped_total = swapped_total.saturating_add(available_qty);
            ctx.artifacts.info(format!(
                "swap_stream_submit direction={} swap={} qty={} swapped_total={} planned_qty={} wait_ms={}",
                direction,
                swap_name,
                available_qty,
                swapped_total,
                planned_qty,
                start.elapsed().as_millis()
            ));
            continue;
        }

        let elapsed = start.elapsed();
        if elapsed >= timeout {
            return Ok(swapped_total);
        }
        let remaining = timeout.saturating_sub(elapsed);
        if tokio::time::timeout(remaining, position_changed)
            .await
            .is_err()
        {
            return Ok(swapped_total);
        }
    }
}

async fn place_leg(
    ctx: &AppContext,
    symbol: &str,
    side: TradeSide,
    qty: u64,
) -> Result<Option<String>> {
    if ctx.config.use_market_orders {
        return submit_order(ctx, symbol, qty, side, None).await.map(Some);
    }

    let px = {
        let guard = ctx.state.lock().await;
        marketable_limit_px(
            &guard,
            symbol,
            side,
            ctx.config.marketable_limit_improve_ticks,
        )
    };
    match px {
        Some(price) => submit_order(ctx, symbol, qty, side, Some(price))
            .await
            .map(Some),
        None => Ok(None),
    }
}

async fn submit_order(
    ctx: &AppContext,
    symbol: &str,
    qty: u64,
    side: TradeSide,
    px: Option<u64>,
) -> Result<String> {
    let order_id = {
        let mut guard = ctx.state.lock().await;
        let order_id = guard.reserve_order_id();
        guard
            .open_orders
            .insert(order_id.clone(), LocalOrder { remaining_qty: qty });
        order_id
    };

    let kind = match px {
        Some(price) => Some(NewOrderKind::Limit(manager::LimitOrder { qty, px: price })),
        None => Some(NewOrderKind::Market(manager::MarketOrder { qty })),
    };

    let req = manager::NewOrderRequest {
        symbol: symbol.to_string(),
        id: order_id.clone(),
        side: side.as_proto(),
        kind,
    };

    if ctx
        .tx
        .send(manager::ClientMessageToExchange {
            body: Some(OutboundBody::NewOrder(req)),
        })
        .await
        .is_err()
    {
        let mut guard = ctx.state.lock().await;
        guard.open_orders.remove(&order_id);
        return Err(anyhow!("failed to send order"));
    }

    Ok(order_id)
}

async fn submit_swap(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    swap_name: &str,
    qty: u64,
) -> Result<()> {
    tx.send(manager::ClientMessageToExchange {
        body: Some(OutboundBody::Swap(manager::SwapRequest {
            name: swap_name.to_string(),
            qty,
        })),
    })
    .await
    .map_err(|_| anyhow!("failed to send swap request"))?;
    Ok(())
}

async fn submit_tracked_swap(ctx: &AppContext, swap_name: &str, qty: u64) -> Result<()> {
    {
        let mut guard = ctx.state.lock().await;
        guard.pending_swaps.push_back(PendingSwap {
            name: swap_name.to_string(),
            qty,
        });
    }

    if let Err(err) = submit_swap(&ctx.tx, swap_name, qty).await {
        let mut guard = ctx.state.lock().await;
        remove_pending_swap(&mut guard, swap_name, qty);
        return Err(err);
    }

    Ok(())
}

async fn cancel_open_orders_if_any(ctx: &AppContext, reason: &str) -> Result<()> {
    let open_order_count = {
        let guard = ctx.state.lock().await;
        guard.open_orders.len()
    };
    if open_order_count == 0 {
        return Ok(());
    }

    ctx.artifacts.info(format!(
        "cancel_open_orders reason={} open_orders={}",
        reason, open_order_count
    ));
    cancel_all_open_orders(ctx).await
}

async fn flatten_all_positions(ctx: &AppContext) -> Result<()> {
    cancel_all_open_orders(ctx).await?;
    sleep(Duration::from_millis(50)).await;

    let positions = {
        let guard = ctx.state.lock().await;
        SYMBOLS
            .iter()
            .filter_map(|symbol| {
                let pos = *guard.positions.get(*symbol).unwrap_or(&0);
                if pos == 0 {
                    None
                } else {
                    Some((symbol.to_string(), pos))
                }
            })
            .collect::<Vec<_>>()
    };

    for (symbol, pos) in positions {
        let side = if pos > 0 {
            TradeSide::Sell
        } else {
            TradeSide::Buy
        };
        let qty = pos.unsigned_abs();
        let _ = submit_order(ctx, &symbol, qty, side, None).await;
        ctx.artifacts.warn(format!(
            "flatten_submit symbol={} side={} qty={}",
            symbol,
            side.as_str(),
            qty
        ));
    }
    Ok(())
}

async fn cancel_all_open_orders(ctx: &AppContext) -> Result<()> {
    let order_ids = {
        let guard = ctx.state.lock().await;
        guard.open_orders.keys().cloned().collect::<Vec<_>>()
    };
    for order_id in order_ids {
        ctx.tx
            .send(manager::ClientMessageToExchange {
                body: Some(OutboundBody::CancelOrder(manager::CancelOrderRequest {
                    id: order_id,
                })),
            })
            .await
            .map_err(|_| anyhow!("failed to send cancel request"))?;
    }
    Ok(())
}

async fn shutdown(ctx: &AppContext) -> Result<()> {
    ctx.artifacts.info("shutdown_start");
    cancel_all_open_orders(ctx).await?;
    sleep(Duration::from_millis(100)).await;
    Ok(())
}

async fn status_loop(ctx: AppContext) {
    let interval = Duration::from_secs_f64(ctx.config.status_interval_seconds);
    loop {
        {
            let guard = ctx.state.lock().await;
            if guard.shutting_down {
                break;
            }
            let arb_now = compute_arb(&guard, &ctx.config);
            let arb_str = match arb_now {
                Some(candidate) => format!(
                    "{} qty={} edge={:.2}",
                    candidate.direction, candidate.qty, candidate.estimated_profit_ticks_per_unit
                ),
                None => "none".to_string(),
            };
            ctx.artifacts.info(format!(
                "status pnl={:.2} cash={} arbs={} buy={} sell={} est_total_ticks={:.2} in_flight={} open_orders={} pending_swaps={} arb_now={} pos={}",
                estimate_pnl(&guard),
                guard.cash,
                guard.arb_count,
                guard.arb_buy_count,
                guard.arb_sell_count,
                guard.total_estimated_arb_ticks,
                guard.arb_in_flight,
                guard.open_orders.len(),
                guard.pending_swaps.len(),
                arb_str,
                Value::Object(current_positions_value(&guard)),
            ));
        }
        sleep(interval).await;
    }
}

fn compute_arb(state: &BotState, config: &BotConfig) -> Option<ArbCandidate> {
    if !all_quotes_valid(state, config) {
        return None;
    }

    let etf = state.tob.get("ETF")?;
    let a = state.tob.get("A")?;
    let b = state.tob.get("B")?;
    let c = state.tob.get("C")?;

    let etf_bid = etf.bid? as f64;
    let etf_ask = etf.ask? as f64;
    let comp_bids = a.bid? as f64 + b.bid? as f64 + c.bid? as f64;
    let comp_asks = a.ask? as f64 + b.ask? as f64 + c.ask? as f64;

    let buy_profit = comp_bids - etf_ask - SWAP_FEE_TICKS;
    let sell_profit = etf_bid - comp_asks - SWAP_FEE_TICKS;

    let etf_pos = *state.positions.get("ETF").unwrap_or(&0);
    let a_pos = *state.positions.get("A").unwrap_or(&0);
    let b_pos = *state.positions.get("B").unwrap_or(&0);
    let c_pos = *state.positions.get("C").unwrap_or(&0);

    let buy_size = min_u64s(&[
        etf.ask_qty?,
        a.bid_qty?,
        b.bid_qty?,
        c.bid_qty?,
        positive_to_u64(config.max_net_etf - etf_pos)?,
        positive_to_u64(config.max_net_stock + a_pos)?,
        positive_to_u64(config.max_net_stock + b_pos)?,
        positive_to_u64(config.max_net_stock + c_pos)?,
        config.max_arb_size,
    ]);

    let sell_size = min_u64s(&[
        etf.bid_qty?,
        a.ask_qty?,
        b.ask_qty?,
        c.ask_qty?,
        positive_to_u64(config.max_net_etf + etf_pos)?,
        positive_to_u64(config.max_net_stock - a_pos)?,
        positive_to_u64(config.max_net_stock - b_pos)?,
        positive_to_u64(config.max_net_stock - c_pos)?,
        config.max_arb_size,
    ]);

    let mut candidates = Vec::new();
    if buy_profit >= config.min_arb_profit && buy_size > 0 {
        candidates.push(ArbCandidate {
            direction: "buy_etf",
            estimated_profit_ticks_per_unit: buy_profit,
            qty: buy_size,
            swap_name: "fromETF",
            legs: vec![
                ArbLeg {
                    symbol: "ETF",
                    side: TradeSide::Buy,
                },
                ArbLeg {
                    symbol: "A",
                    side: TradeSide::Sell,
                },
                ArbLeg {
                    symbol: "B",
                    side: TradeSide::Sell,
                },
                ArbLeg {
                    symbol: "C",
                    side: TradeSide::Sell,
                },
            ],
        });
    }
    if sell_profit >= config.min_arb_profit && sell_size > 0 {
        candidates.push(ArbCandidate {
            direction: "sell_etf",
            estimated_profit_ticks_per_unit: sell_profit,
            qty: sell_size,
            swap_name: "toETF",
            legs: vec![
                ArbLeg {
                    symbol: "ETF",
                    side: TradeSide::Sell,
                },
                ArbLeg {
                    symbol: "A",
                    side: TradeSide::Buy,
                },
                ArbLeg {
                    symbol: "B",
                    side: TradeSide::Buy,
                },
                ArbLeg {
                    symbol: "C",
                    side: TradeSide::Buy,
                },
            ],
        });
    }

    candidates.into_iter().max_by(|left, right| {
        left.estimated_profit_ticks_per_unit
            .partial_cmp(&right.estimated_profit_ticks_per_unit)
            .unwrap_or(std::cmp::Ordering::Equal)
    })
}

fn derive_swap_qty(state: &BotState, direction: &str) -> u64 {
    let etf_pos = *state.positions.get("ETF").unwrap_or(&0);
    let a_pos = *state.positions.get("A").unwrap_or(&0);
    let b_pos = *state.positions.get("B").unwrap_or(&0);
    let c_pos = *state.positions.get("C").unwrap_or(&0);

    if direction == "buy_etf" {
        positive_to_u64(min_i64s(&[etf_pos, -a_pos, -b_pos, -c_pos])).unwrap_or(0)
    } else {
        positive_to_u64(min_i64s(&[-etf_pos, a_pos, b_pos, c_pos])).unwrap_or(0)
    }
}

fn pending_swap_qty_for(state: &BotState, swap_name: &str) -> u64 {
    state
        .pending_swaps
        .iter()
        .filter(|pending| pending.name == swap_name)
        .fold(0_u64, |total, pending| total.saturating_add(pending.qty))
}

fn remove_pending_swap(state: &mut BotState, swap_name: &str, qty: u64) -> bool {
    let Some(index) = state
        .pending_swaps
        .iter()
        .position(|pending| pending.name == swap_name && pending.qty == qty)
    else {
        return false;
    };
    state.pending_swaps.remove(index);
    true
}

fn all_quotes_valid(state: &BotState, config: &BotConfig) -> bool {
    let now = Instant::now();
    for symbol in SYMBOLS {
        let Some(last_update) = state.mid_update_time.get(symbol) else {
            return false;
        };
        if now.duration_since(*last_update).as_secs_f64() > config.max_component_age_seconds {
            return false;
        }
        let Some(tob) = state.tob.get(symbol) else {
            return false;
        };
        let (Some(bid), Some(ask), Some(bid_qty), Some(ask_qty)) =
            (tob.bid, tob.ask, tob.bid_qty, tob.ask_qty)
        else {
            return false;
        };
        if ask <= bid || bid_qty == 0 || ask_qty == 0 {
            return false;
        }
        if ask - bid > config.max_leg_spread {
            return false;
        }
    }
    true
}

fn marketable_limit_px(
    state: &BotState,
    symbol: &str,
    side: TradeSide,
    improve_ticks: u64,
) -> Option<u64> {
    let tob = state.tob.get(symbol)?;
    match side {
        TradeSide::Buy => tob.ask.map(|ask| ask.saturating_add(improve_ticks)),
        TradeSide::Sell => tob.bid.map(|bid| bid.saturating_sub(improve_ticks).max(1)),
    }
}

fn top_of_book(book: &OrderBook) -> TopOfBook {
    let bid = book
        .bids
        .iter()
        .filter(|(_, qty)| **qty > 0)
        .max_by_key(|(px, _)| *px)
        .map(|(px, qty)| (*px, *qty as u64));
    let ask = book
        .asks
        .iter()
        .filter(|(_, qty)| **qty > 0)
        .min_by_key(|(px, _)| *px)
        .map(|(px, qty)| (*px, *qty as u64));

    TopOfBook {
        bid: bid.map(|(px, _)| px),
        bid_qty: bid.map(|(_, qty)| qty),
        ask: ask.map(|(px, _)| px),
        ask_qty: ask.map(|(_, qty)| qty),
        mid: match (bid, ask) {
            (Some((bpx, _)), Some((apx, _))) => Some((bpx as f64 + apx as f64) / 2.0),
            _ => None,
        },
    }
}

fn build_top_event(symbol: &str, old: Option<&TopOfBook>, new: &TopOfBook) -> Option<Value> {
    if old == Some(new) {
        return None;
    }
    Some(json!({
        "symbol": symbol,
        "best_bid_px": new.bid,
        "best_bid_qty": new.bid_qty,
        "best_ask_px": new.ask,
        "best_ask_qty": new.ask_qty,
        "mid_px": new.mid,
    }))
}

fn news_payload_and_suspend(news: &manager::NewsEvent) -> (Value, bool) {
    match news.data.as_ref() {
        Some(manager::news_event::Data::Structured(structured)) => {
            match structured.subtype.as_ref() {
                Some(manager::structured_news::Subtype::Earnings(earnings)) => (
                    json!({
                        "tick": news.tick,
                        "kind": "structured",
                        "symbol": news.symbol,
                        "new_data": {
                            "asset": earnings.asset,
                            "value": earnings.value,
                            "structured_subtype": "earnings",
                        }
                    }),
                    true,
                ),
                Some(manager::structured_news::Subtype::CpiPrint(cpi)) => (
                    json!({
                        "tick": news.tick,
                        "kind": "structured",
                        "symbol": news.symbol,
                        "new_data": {
                            "forecast": cpi.forecast,
                            "actual": cpi.actual,
                            "structured_subtype": "cpi_print",
                        }
                    }),
                    true,
                ),
                Some(manager::structured_news::Subtype::Petition(petition)) => (
                    json!({
                        "tick": news.tick,
                        "kind": "structured",
                        "symbol": news.symbol,
                        "new_data": {
                            "asset": petition.asset,
                            "new_signatures": petition.new_signatures,
                            "cumulative": petition.cumulative,
                            "structured_subtype": "petition",
                        }
                    }),
                    false,
                ),
                None => (
                    json!({
                        "tick": news.tick,
                        "kind": "structured",
                        "symbol": news.symbol,
                        "new_data": {
                            "structured_subtype": null,
                        }
                    }),
                    false,
                ),
            }
        }
        Some(manager::news_event::Data::Unstructured(unstructured)) => (
            json!({
                "tick": news.tick,
                "kind": "unstructured",
                "symbol": news.symbol,
                "new_data": {
                    "content": unstructured.content,
                    "type": unstructured.message_type,
                }
            }),
            true,
        ),
        None => (
            json!({
                "tick": news.tick,
                "kind": "unknown",
                "symbol": news.symbol,
            }),
            false,
        ),
    }
}

fn estimate_pnl(state: &BotState) -> f64 {
    let mut pnl = state.cash as f64;
    for symbol in SYMBOLS {
        let pos = *state.positions.get(symbol).unwrap_or(&0);
        if pos == 0 {
            continue;
        }
        if let Some(mark) = mark_for_symbol(state, symbol, pos) {
            pnl += mark * pos as f64;
        }
    }
    pnl
}

fn mark_for_symbol(state: &BotState, symbol: &str, position: i64) -> Option<f64> {
    let tob = state.tob.get(symbol)?;
    if position > 0 {
        if let Some(bid) = tob.bid {
            return Some(bid as f64);
        }
    } else if position < 0 {
        if let Some(ask) = tob.ask {
            return Some(ask as f64);
        }
    }
    tob.mid
        .or_else(|| state.last_trade.get(symbol).map(|trade| trade.price as f64))
}

fn current_positions_value(state: &BotState) -> serde_json::Map<String, Value> {
    let mut out = serde_json::Map::new();
    for (symbol, value) in &state.positions {
        out.insert(symbol.clone(), json!(value));
    }
    out.insert("cash".to_string(), json!(state.cash));
    out
}

async fn current_positions_snapshot(state: &SharedState) -> HashMap<String, Value> {
    let guard = state.lock().await;
    current_positions_value(&guard).into_iter().collect()
}

async fn send_auth(
    tx: &mpsc::Sender<manager::ClientMessageToExchange>,
    username: &str,
    password: &str,
) -> Result<()> {
    tx.send(manager::ClientMessageToExchange {
        body: Some(OutboundBody::Authenticate(manager::AuthenticateRequest {
            username: username.to_string(),
            password: password.to_string(),
        })),
    })
    .await
    .map_err(|_| anyhow!("failed to send auth request"))?;
    Ok(())
}

fn load_env_file(path: &Path) -> HashMap<String, String> {
    let Ok(contents) = fs::read_to_string(path) else {
        return HashMap::new();
    };
    contents
        .lines()
        .filter_map(|raw| {
            let line = raw.trim();
            if line.is_empty() || line.starts_with('#') || !line.contains('=') {
                return None;
            }
            let (key, value) = line.split_once('=')?;
            Some((
                key.trim().to_string(),
                value
                    .trim()
                    .trim_matches('"')
                    .trim_matches('\'')
                    .to_string(),
            ))
        })
        .collect()
}

fn redact_argv(args: &[String]) -> Vec<String> {
    let mut redacted = Vec::with_capacity(args.len());
    let mut hide_next = false;
    for arg in args {
        if hide_next {
            redacted.push("***REDACTED***".to_string());
            hide_next = false;
            continue;
        }
        if arg == "--password" {
            redacted.push(arg.clone());
            hide_next = true;
            continue;
        }
        if let Some((prefix, _)) = arg.split_once("--password=") {
            if prefix.is_empty() {
                redacted.push("--password=***REDACTED***".to_string());
                continue;
            }
        }
        redacted.push(arg.clone());
    }
    redacted
}

fn normalize_host(host: &str) -> String {
    if host.starts_with("http://") || host.starts_with("https://") {
        host.to_string()
    } else {
        format!("http://{host}")
    }
}

fn now_rfc3339() -> String {
    format_rfc3339_millis(SystemTime::now()).to_string()
}

fn current_epoch_millis() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn positive_to_u64(value: i64) -> Option<u64> {
    if value <= 0 {
        Some(0)
    } else {
        u64::try_from(value).ok()
    }
}

fn min_u64s(values: &[u64]) -> u64 {
    values.iter().copied().min().unwrap_or(0)
}

fn min_i64s(values: &[i64]) -> i64 {
    values.iter().copied().min().unwrap_or(0)
}
