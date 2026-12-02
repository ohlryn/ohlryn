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
    manual?: ManualSummary | null;
    entry_blocks?: EntryBlock[];
    account_balance?: AccountBalance;
    open_position_count?: number | null;
    uptime_seconds?: number;
}

export interface Position {
    entry_origin?: 'operator' | 'signal' | null;
    pair: string;
    side: string;
    amount: number;
    entry_price: number;
    current_price: number;
    /** Null when the ledger's quantity differs from the account's. */
    unrealized_pnl: number | null;
    unrealized_pnl_pct: number | null;
    venue_mismatch?: boolean;
    cost_basis?: 'ledger' | 'estimated_after_mismatch';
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
    signal?: SignalState | null;
    manual_position?: ManualHolding | null;
    entry_blocks?: EntryBlock[];
    position: Position | null;
    active_orders: Order[];
    grid_orders: GridOrder[];
    chart_config?: ChartsConfig;
    /** The leverage this symbol is bound at and who fixes it, from the run's own state. Absent from a server older than it; `null` from one that cannot say. */
    leverage_binding?: { leverage: number | null; fixed_by: string | null } | null;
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
    /** Who opened it: the operator from the screen, or the strategy's signal. */
    entry_origin?: 'operator' | 'signal' | null;
    exit_origin?: 'operator' | 'signal' | null;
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
    /** The settlement currency every amount is counted in; absent from older servers. */
    currency?: string;
    total_equity: number;
    wallet_balance: number;
    free: number;
    used: number;
    unrealized_pnl: number;
}

/** What the account behind a connection counts amounts in, and whether it has margin. */
export interface VenueFacts {
    /** `null` until the run has read a balance. */
    currency: string | null;
    /** No margin: so no leverage, no funding and nothing sold short. */
    cash_account: boolean;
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
    total_unrealized_pnl: number | null;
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
}

export interface RiskStatus {
    availability?: { reference: 'available' | 'unavailable' | 'unverified' | 'mismatch' | 'stale' };
    reference_reason?: string | null;
    reference_drawdown_pct?: number | null;
    reference_drawdown_basis?: string;
    reference_equity?: number | null;
    reference_peak?: number | null;
    reference_identity?: { runtime_id: string; strategy_id: string; exchange: string; fingerprint: string } | null;
    reference_failure?: { attempted_at: string; reason: string } | null;
    strategy_id: string;
    has_reference: boolean | null;
    reference_trade_count: number | null;
    vanilla_trades?: RiskReferenceTrade[] | null;
    ref_data_end: string | null;
    ref_generated_at: string | null;
}

/** One closing level of a manual holding: a take profit or a stop loss, for the whole or a fixed amount. */
export interface ManualExitLevel {
    cancel_fingerprint?: string;
    order_family?: 'ordinary' | 'algo';
    position_side?: string;
    position_side_known?: boolean;
    close_position?: boolean | null;
    /** Venue observations belong to the account; explicit cancellation uses their venue identity. */
    source?: 'managed' | 'venue';
    venue_order_id?: string;
    exit_id: string;
    role: 'tp' | 'sl';
    /** TP: `limit` rests, `market` fires at a trigger. SL is always a stop market. */
    kind: 'limit' | 'market';
    price: number;
    /** Coin quantity, or null for the whole holding (Full). */
    quantity: number | null;
    client_order_id: string | null;
    /** Why the venue would not take it, until it changes. */
    refused: string | null;
    /** Why the bot holds it back now (below the venue minimum). */
    not_sent?: string | null;
    created_at: string | null;
    updated_at: string | null;
    /** What it covers of the holding now. */
    covers: number;
    order_status: string | null;
    reduce_only: boolean | null;
    locks_profit: boolean;
}

export interface ManualRiskNow {
    /** Signed: positive is a loss, negative a profit locked. Null with no stop. */
    amount: number | null;
    coverage: number;
    pct_capital: number | null;
    pct_equity: number | null;
}

/** The operator's own holding on one instrument, beside the strategies and never one of them. */
export type OrderOrigin = 'manual_tab' | 'venue_external' | 'venue_system' | 'unknown';
export interface OrderProvenance {
    origin?: OrderOrigin;
    origin_detail?: string;
    execution_id?: string;
    venue_client_order_id?: string;
    parent_order_id?: string;
    parent_client_order_id?: string;
    collection_path?: string;
    exchange_at?: string | null;
    fee_status?: string;
    commission?: number;
    commission_asset?: string;
}
export interface AccountOrderObservation {
    position_side_known?: boolean;
    cancel_fingerprint?: string;
    position_side?: string;
    reduce_only?: boolean | null;
    close_position_known?: boolean;
    remaining_quantity?: number;
    instrument_id: string;
    venue_order_id: string;
    client_order_id: string;
    order_family: string;
    origin: OrderOrigin;
    origin_detail?: string;
    owner: string;
    order_type: string;
    side: string;
    status: string;
    quantity: number;
    filled_quantity: number;
    price: number;
    average_price: number;
    updated_at: string;
    event_at?: string | null;
    collection_path: string;
    collection_paths?: string[];
    parent_order_id: string;
    parent_client_order_id: string;
    actual_order_id: string;
    conditional_triggered: boolean;
    close_position: boolean;
    actions: {request_id: string; action: string; via: string; at: string; status: string}[];
}

export interface ManualHolding {
    pnl_model?: 'linear' | 'inverse' | 'unknown';
    contract_multiplier?: number;
    settlement_currency?: string | null;
    origins?: OrderOrigin[];
    fees_confirmed?: boolean;
    position_id: number;
    instrument_id: string;
    side: 'long' | 'short';
    amount: number;
    average_price: number;
    leverage: number;
    mark_price: number | null;
    unrealized_pnl: number | null;
    fees: number;
    funding_fee: number;
    /** `dashboard`, `venue_app`, `registered` or `unknown`. */
    source: string;
    opened_at: string;
    updated_at: string;
    exits: ManualExitLevel[];
    risk: ManualRiskNow;
    /** Signed sum the strategies hold on this instrument. */
    strategies: number;
    /** Strategies lean the other way: the closing levels go out as plain orders, not reduce-only. */
    plain_exits: boolean;
}

/** A closing level an entry order carries until it fills. */
export interface ManualAttachedExit {
    role: 'tp' | 'sl';
    kind: 'limit' | 'market';
    price: number;
    /** Share of the entry's fill, or null for Full. */
    fraction: number | null;
}

export interface ManualOrder {
    origin?: OrderOrigin;
    client_order_id: string;
    instrument_id: string;
    side: 'buy' | 'sell';
    order_type: string;
    price: number | null;
    amount: number;
    filled: number;
    status: string;
    risk: string | null;
    created_at: string;
    exits: ManualAttachedExit[];
}

/** What the account holds on one instrument that no strategy and no manual holding explains. */
export interface ManualResidual {
    instrument_id: string;
    /** Signed: venue − strategies − manual. Registering books exactly this. */
    residual: number;
    strategies: number;
    manual: number;
    venue: number;
    /** Whether exposure-increasing orders on the instrument are held for it. */
    entries_held: boolean;
}

export interface ManualAccount {
    wallet: number | null;
    available: number | null;
    unrealized_pnl: number | null;
    margin_policy: string | null;
}

export interface ManualSection {
    account_order_history_truncated?: boolean;
    account_orders?: AccountOrderObservation[];
    external_tracking_errors?: Record<string, string>;
    owner: 'manual';
    /** Instruments this run's strategies trade. */
    instruments: string[];
    observed_at: string | null;
    account?: ManualAccount;
    holdings: ManualHolding[];
    orders?: ManualOrder[];
    residuals: ManualResidual[];
    watchlist?: string[];
}

export interface ManualInstrumentRow {
    instrument_id: string;
    strategy_id: string | null;
    strategy_leverage: number | null;
    held: boolean;
    watched: boolean;
}

export interface ManualQuote {
    instrument_id: string;
    tradable: boolean;
    refusal: string | null;
    price: number | null;
    mark_price: number | null;
    funding_rate: number | null;
    next_funding_at: string | null;
    price_precision: number | null;
    min_quantity: number | null;
    min_notional: number | null;
    leverage: number | null;
    /** `strategy`, `manual_holding`, or null when the operator may choose. */
    leverage_fixed_by: string | null;
    declared_by: string[];
    strategy_positions: { strategy_id: string; side: string; amount: number }[];
    strategy_net: number | null;
}

export interface ManualRiskEvent {
    id: number;
    position_id: number;
    symbol: string;
    side: string;
    at: string;
    kind: string;
    cause: string;
    quantity: number;
    average_price: number;
    stops: { price: number; quantity: number }[];
    mark_price: number | null;
    capital: number | null;
    unrealized_pnl: number | null;
    risk: number | null;
    risk_pct_capital: number | null;
    risk_pct_equity: number | null;
    coverage: number | null;
}

export interface ManualClosedPosition {
    origins?: OrderOrigin[];
    realized_pnl?: number;
    fees?: number | null;
    fills?: {timestamp: string; position_effect: string; amount: number; avg_price: number; provenance?: OrderProvenance; fees: number | null}[];
    position_id: number;
    instrument_id: string;
    side: string;
    opened_at: string;
    closed_at: string;
    closed_by: string;
    max_risk_pct_capital: number | null;
    events: number;
}

export interface EntryBlock {
    block_id: number;
    scope: 'bot' | 'instrument' | 'strategy';
    target: string | null;
    starts_at: string;
    ends_at: string | null;
    cancel_pending: boolean;
    include_operator: boolean;
    reason: string | null;
    created_at: string;
    requested_by: string;
    lifted_at: string | null;
    lift_reason: string | null;
    cancelled_at: string | null;
    status?: 'active' | 'scheduled' | 'ended' | 'lifted';
}

/** What a strategy's last decided candle asked for here, and what came of it. */
export interface SignalState {
    state: 'known' | 'unknown';
    closed_at?: string;
    decision?: 'long' | 'short' | null;
    result?: string;
    reason?: string | null;
    plan?: { side: 'long' | 'short'; price: number; order_type: string; valid_until: string } | null;
    next_decision_at: string | null;
}

export interface ManualSummary {
    positions: number;
    orders: number;
    review: number;
    sl_risk: number;
}

/** Optional Manual chart reads, negotiated independently of the order screen. */
export interface ChartParameter {
    name: string;
    type: 'boolean' | 'enum' | 'integer' | 'number';
    default: number | string | boolean;
    min?: number;
    max?: number;
    choices?: string[];
}
export interface ChartIndicator {
    id: string;
    params: ChartParameter[];
    outputs: { column: string; pane: 'main' | 'separate'; style: 'line' | 'histogram' | 'candle' }[];
    default_pane: 'main' | 'separate';
    output_variants?: Record<string, string[]>;
    constraints?: string[];
    warmup: string;
}
export interface ChartSpec {
    instance_id: string;
    id: string;
    params: Record<string, number | string | boolean>;
    pane?: 'main' | 'separate';
}
export interface ChartSetting extends ChartSpec {
    visible: boolean;
    hiddenColumns: string[];
}
export interface ChartCapabilities {
    version: number;
    timeframes: { id: string; label: string; supported: boolean; reason?: string | null; interval_kind: string }[];
    indicators: ChartIndicator[];
    limits: { instances: number; series: number; window_bars: number };
}
export interface ChartPage {
    candles: Candle[];
    next_before: number | null;
    has_more: boolean | null;
    boundary_reason: string;
}
export interface ChartIndicatorSeries {
    instance_id: string;
    column: string;
    pane: 'main' | 'separate';
    style: 'line' | 'histogram' | 'candle';
    points: { time: number; value: number | null }[];
    status: string;
    null_reason?: string | null;
}
export interface ChartCalculation {
    spec_hash: string;
    calculation_origin: number | null;
    input_end: number | null;
    series: ChartIndicatorSeries[];
    status: string;
}

/** One recorded Manual execution; registration and release are excluded. */
export interface ManualFill {
    provenance?: OrderProvenance;
    fees?: number | null;
    id: string;
    position_id: number;
    instrument_id: string;
    at: string;
    effect: 'open' | 'add' | 'reduce' | 'close';
    side: 'long' | 'short';
    price: number;
    quantity: number;
    realized_pnl: number | null;
}
export interface ManualFillPage {
    status: 'ready' | 'not-recorded';
    fills: ManualFill[];
    truncated: boolean;
    omitted: number;
}
