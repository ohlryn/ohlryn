export interface BotStatus {
    pair: string;
    timeframe: string;
    strategy_name: string;
    config_name: string;
    is_running: boolean;
    exchange: string;
    /** What the run does with orders. `paper` fills in the run's own book, never at the venue. */
    order_mode?: 'disabled' | 'paper' | 'enabled';
    last_updated: string | null;
    current_price: number | null;
    price_precision: number;
    is_cross_sectional?: boolean;
    position_side?: 'LONG' | 'SHORT' | null;
}

export interface BotsResponse {
    bots: BotStatus[];
    streams: StreamStatus[];
    account_balance?: AccountBalance;
    open_position_count?: number | null;
    uptime_seconds?: number;
}

export interface Position {
    pair: string;
    side: string;
    amount: number;
    entry_price: number;
    current_price: number;
    unrealized_pnl: number;
    unrealized_pnl_pct: number;
    leverage: number;
    entry_time: string;
    stop_loss: number | null;
    take_profit: number | null;
    take_profit_percent: number | null;
    // signed funding cost accrued so far (positive = paid, negative = received)
    funding_fee?: number | null;
    orders?: Order[];
    custom_data?: Record<string, unknown>;
    is_managed?: boolean;
    strategy_id?: string | null;
    // the initial stop's cost against the account at entry: realized capital, then equity
    risk_pct?: number | null;
    risk_pct_equity?: number | null;
}

export interface Order {
    order_id: string | null;
    client_order_id: string | null;
    pair: string;
    side: string;
    type: string;
    price: number | null;
    amount: number;
    status: string;
    timestamp: string;
    position_effect: string | null;  // "open" | "close" | "add" | "reduce"
    tag: string | null;
    fees: number | null;
    slippage: number | null;
    reference_price?: number | null;
    slippage_availability?: 'available' | 'unavailable';
    slippage_pct?: number | null;
}

export interface GridOrder {
    amount_unit?: "base" | "stake";
    level: number;
    price: number;
    side: string;
    amount: number;
    order_id: string;
    is_active: boolean;
    pair?: string;
}

export interface BotDetail {
    status: BotStatus;
    position: Position | null;
    active_orders: Order[];
    grid_orders: GridOrder[];
    chart_config?: ChartsConfig;
}

export interface IndicatorConfig {
    color?: string;
    width?: number;
    type?: string;
}

export interface ChartsConfig {
    main_plot?: Record<string, IndicatorConfig>;
    sub_plots?: Record<string, Record<string, IndicatorConfig>>;
}

export type ControlAction = "start" | "stop" | "close_position" | "cancel_all_orders";

export interface ControlCommand {
    action: ControlAction;
    strategy_id?: string;
}

export interface Candle {
    time: number;
    open: number;
    high: number;
    low: number;
    close: number;
    volume: number;
    indicators?: Record<string, number | null>;
    signals?: Record<string, boolean | null>;
}

export interface TradeHistory {
    cost_availability?: "available" | "unavailable";
    trade_id: number | null;
    pair: string;
    side: string;
    type: string;
    entry_price: number;
    exit_price: number | null;
    amount: number;
    entry_time: string; // ISO string
    exit_time: string | null;
    pnl: number | null;
    pnl_pct: number | null;
    exit_reason: string | null;
    is_open: boolean;
    leverage: number;
    fees: number | null;
    // signed cost fields (positive = paid, negative = received); optional for pre-cost-ledger responses
    funding_fee?: number;
    total_costs?: number | null;
    net_pnl?: number | null;
    slippage: number;
    slippage_availability?: 'available' | 'partial' | 'unavailable';
    slippage_pct?: number | null;
    orders?: Order[];
    custom_data?: Record<string, unknown>;
    risk_pct?: number | null;
    risk_pct_equity?: number | null;
    strategy_id?: string | null;
}

export interface PairPerformance {
    provisional_total_fees?: number;
    provisional_total_funding_fee?: number;
    provisional_total_costs?: number;
    provisional_net_pnl?: number;
    provisional_cost_source?: 'confirmed_ledger' | 'stored_trade_and_confirmed_ledger';
    stored_cost_trade_count?: number;
    cost_availability?: "available" | "unavailable";
    unconfirmed_cost_trade_count?: number;
    pair: string;
    total_pnl: number;
    total_fees: number | null;
    // signed cost fields (positive = paid, negative = received); optional for pre-cost-ledger responses
    total_funding_fee?: number | null;
    total_costs?: number | null;
    net_pnl?: number | null;
    trade_count: number;
    win_count: number;
    loss_count: number;
    win_rate: number;
    avg_return_pct: number;
    profit_factor: number;
    best_trade_pnl: number;
    worst_trade_pnl: number;
    max_consecutive_losses: number;
    avg_duration_minutes: number;
    long_count: number;
    short_count: number;
}

export interface PeriodReturn {
    provisional_total_fees?: number;
    provisional_total_funding_fee?: number;
    provisional_total_costs?: number;
    provisional_net_pnl?: number;
    provisional_cost_source?: 'confirmed_ledger' | 'stored_trade_and_confirmed_ledger';
    stored_cost_trade_count?: number;
    cost_availability?: "available" | "unavailable";
    unconfirmed_cost_trade_count?: number;
    period: string;
    pnl: number;
    fees: number | null;
    // signed cost fields (positive = paid, negative = received); optional for pre-cost-ledger responses
    funding_fee?: number;
    total_costs?: number | null;
    net_pnl?: number | null;
    trade_count: number;
    win_rate: number;
}

export interface CumulativePnlPoint {
    time: number;
    pnl: number;
}

export interface LogResponse {
    cursor_kind?: 'byte_offset' | 'entry_id';
    truncated?: boolean;
    lines: string[];
    cursor: number;
    file_name: string;
}

export interface AccountBalance {
    total_equity: number;
    wallet_balance: number;
    free: number;
    used: number;
    unrealized_pnl: number;
}

export interface StrategyInfo {
    config_path: string;
    config_content: Record<string, unknown>;
    strategy_name: string;
    strategy_file: string;
    strategy_source: string;
}

export interface CashFlowEntry {
    event_id: string;
    kind: 'deposit' | 'withdrawal';
    amount: number;
    asset: string;
    event_time: string;
}

export interface AccountCapital {
    basis: { amount: number; currency: string; effective_at: string; history_scope: string } | null;
    current_equity: number | null;
    observed_at: string | null;
    equity_history: { timestamp: string; equity: number; adjusted_equity: number | null; drawdown_pct: number | null }[];
    metrics: { profit_on_baseline_pct: number | null; max_drawdown_pct: number | null; return_from?: string | null; drawdown_from?: string | null; from?: string | null; to: string | null };
    cashflows: { availability: string; reason?: string | null; entries?: CashFlowEntry[] };
}

export interface ManualCashFlowWindow {
    id: number;
    observed_from: string;
    observed_to: string;
    note: string | null;
    flows: { kind: 'deposit' | 'withdrawal'; amount: number; asset: string; event_time: string }[];
    created_at: string;
    updated_at: string;
}

export interface CapitalPageData {
    account_capital: AccountCapital | null;
    manual_cash_flow_windows: ManualCashFlowWindow[];
}

export interface CostReconcileStatus {
    last_success: string | null;
    failure_count: number;
    last_error: string | null;
    orphan_funding_events: number;
    pending_reconciles: number;
    unavailable_reconciles: number;
    unmatched_events: number;
}

export interface PerformanceData {
    provisional_total_fees?: number;
    provisional_total_funding_fee?: number;
    provisional_total_costs?: number;
    provisional_net_pnl?: number;
    provisional_cost_source?: 'confirmed_ledger' | 'stored_trade_and_confirmed_ledger';
    stored_cost_trade_count?: number;
    account_capital?: AccountCapital;
    cost_availability?: "available" | "unavailable";
    unconfirmed_cost_trade_count?: number;
    total_pnl: number;
    total_unrealized_pnl: number;
    total_fees: number | null;
    // signed cost fields (positive = paid, negative = received); optional for pre-cost-ledger responses
    total_funding_fee?: number | null;
    total_costs?: number | null;
    net_pnl?: number | null;
    initial_capital: number | null;
    capital_basis?: string;
    current_capital: number;
    roi_pct: number | null;
    account_balance: AccountBalance | null;
    ath_capital?: number;
    ath_drawdown_pct?: number;
    trade_count: number;
    win_count: number;
    loss_count: number;
    win_rate: number;
    avg_return_pct: number;
    profit_factor: number;
    best_trade_pnl: number;
    worst_trade_pnl: number;
    max_consecutive_losses: number;
    avg_duration_minutes: number;
    first_trade_time: string | null;
    last_trade_time: string | null;
    per_pair: PairPerformance[];
    daily_returns: PeriodReturn[];
    weekly_returns: PeriodReturn[];
    monthly_returns: PeriodReturn[];
    yearly_returns: PeriodReturn[];
    cumulative_pnl: CumulativePnlPoint[];
    cumulative_pnl_gross: CumulativePnlPoint[];
    cumulative_pnl_provisional?: CumulativePnlPoint[];
    available_pairs?: string[];
    available_strategies?: string[];
    scope?: {
        pairs: string[];
        strategy_ids: string[];
    };
}

export interface StreamStatus {
    stream_type: string;
    connection_state: "disconnected" | "connecting" | "connected" | "reconnecting" | "unknown";
    availability?: string;
    active: string[];
    pending: string[];
    failed: string[];
    registered: string[];
    expected: string[];
    missing_expected: string[];
}

export interface ManualEntryRequest {
    side: 'long' | 'short';
    stake_amount?: number | null;
    leverage?: number | null;
}

export interface ManualAddRequest {
    stake_amount: number;
}

export interface ManualReduceRequest {
    amount: number;
}

export interface RiskMissedTrade {
    entry_date: string;
    exit_date: string | null;
    pair: string;
    side: string;
    entry_price: number;
    exit_price: number | null;
    pnl: number;
}

export interface RiskReferenceTrade {
    entry_date: string;
    exit_date: string | null;
    pair: string;
    side: string;
    entry_price: number;
    exit_price: number | null;
    pnl: number;
    pnl_pct: number;
    amount: number;
    stake_amount: number;
    leverage: number;
    fees: number;
    slippage: number;
    duration: number;  // seconds
    flags: string[];  // 'blocked' | 'normal' | 'defensive' | 'simulated'
}

export interface RiskStatus {
    availability?: { runtime: string; reference: 'available' | 'unavailable' | 'unverified' | 'mismatch' | 'stale' };
    reference_reason?: string | null;
    reference_drawdown_pct?: number | null;
    reference_drawdown_basis?: string;
    reference_equity?: number | null;
    reference_peak?: number | null;
    reference_identity?: { runtime_id: string; strategy_id: string; exchange: string; fingerprint: string } | null;
    reference_failure?: { attempted_at: string; reason: string } | null;
    strategy_id: string;
    enabled: boolean | null;
    state: 'normal' | 'defensive' | 'blocked' | 'disabled' | 'unavailable';
    scale: number | null;
    drawdown_pct: number | null;
    equity: number | null;
    peak: number | null;
    has_reference: boolean | null;
    has_simulated: boolean | null;
    reference_trade_count: number | null;
    missed_trade_count: number | null;
    missed_trades: RiskMissedTrade[] | null;
    defensive_trade_count: number | null;
    vanilla_trades?: RiskReferenceTrade[] | null;
    simulated_trades?: RiskReferenceTrade[] | null;
    ref_data_end: string | null;
    ref_generated_at: string | null;
    defensive_trigger_pct: number | null;
    cb_trigger_pct: number | null;
    cb_resume_pct: number | null;
}
