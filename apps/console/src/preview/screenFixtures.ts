import type {
    AccountCapital, BotDetail, Candle, GridOrder, ManualQuote, ManualSection,
    PerformanceData, Position, RiskStatus, StrategyInfo,
} from '../types';
import type { UniverseResponse } from '../services/api';
import { sampleBalance, sampleBot, sampleTime, sampleTimestamp } from './fixtures';

export const candles: Candle[] = [120, 123, 121, 125].map((close, i) => ({
    time: sampleTimestamp / 1000 + i * 900,
    open: close - 1, high: close + 2, low: close - 2, close, volume: 20 + i,
}));

export const position: Position = {
    pair: sampleBot.pair, side: 'long', amount: 2.5, entry_price: 120, current_price: 125,
    unrealized_pnl: 12.5, unrealized_pnl_pct: 4.17, leverage: 2, entry_time: sampleTime,
    stop_loss: 115, take_profit: 135, take_profit_percent: null, strategy_id: sampleBot.config_name,
};

export const gridOrder: GridOrder = {
    pair: sampleBot.pair, level: 1, price: 115, side: 'buy', amount: 1, order_id: 'sample-grid', is_active: true,
};

export const botDetail: BotDetail = {
    status: sampleBot, position, active_orders: [], grid_orders: [gridOrder],
};

export const accountCapital: AccountCapital = {
    basis: { amount: 2500, currency: 'USDT', effective_at: sampleTime, history_scope: 'sample' },
    current_equity: 2512.5,
    observed_at: sampleTime,
    equity_history: [{ timestamp: sampleTime, equity: 2512.5, adjusted_equity: 2512.5, drawdown_pct: 0 }],
    metrics: { profit_on_baseline_pct: 0.5, max_drawdown_pct: 0, to: sampleTime },
    cashflows: { availability: 'available', entries: [] },
};

export const emptyPerformance: PerformanceData = {
    total_pnl: 0, total_unrealized_pnl: null, total_fees: null, initial_capital: null,
    current_capital: 0, roi_pct: null, account_balance: null, trade_count: 0, win_count: 0,
    loss_count: 0, win_rate: 0, avg_return_pct: 0, profit_factor: 0, best_trade_pnl: 0,
    worst_trade_pnl: 0, max_consecutive_losses: 0, avg_duration_minutes: 0,
    first_trade_time: null, last_trade_time: null, per_pair: [], daily_returns: [],
    weekly_returns: [], monthly_returns: [], yearly_returns: [], cumulative_pnl: [],
    cumulative_pnl_gross: [],
};

const pnl = [0, 10, 8, 12.5].map((value, i) => ({
    time: sampleTimestamp / 1000 + i * 86400,
    pnl: value,
}));

export const performance: PerformanceData = {
    ...emptyPerformance, account_balance: sampleBalance, account_capital: accountCapital,
    trade_count: 3, win_count: 2, loss_count: 1, win_rate: 2 / 3,
    initial_capital: 2500, current_capital: 2512.5, total_pnl: 12.5, total_unrealized_pnl: 12.5,
    total_fees: 1, net_pnl: 11.5, roi_pct: 0.5,
    cumulative_pnl: pnl, cumulative_pnl_gross: pnl, available_pairs: [sampleBot.pair],
    available_strategies: [sampleBot.config_name],
};

export const risk: RiskStatus = {
    strategy_id: sampleBot.config_name, has_reference: true, reference_trade_count: 3,
    ref_data_end: sampleTime, ref_generated_at: sampleTime,
    availability: { reference: 'available' }, reference_drawdown_pct: -2.5,
};

export const strategy: StrategyInfo = {
    config_path: 'example.json', config_content: { symbol: sampleBot.pair, period: 14 },
    strategy_name: sampleBot.strategy_name, strategy_file: 'example.py',
    strategy_source: 'def signal(prices):\n    return len(prices) >= 14\n',
};

export const universe: UniverseResponse = {
    strategy_id: sampleBot.config_name, strategies: [sampleBot.config_name], last_rebalance: null,
    cached_pairs: 1, open_positions: 1,
    entries: [{ pair: sampleBot.pair, score: 1.25, side: 'LONG', is_position: true, avg_dollar_volume: 55000 }],
};

export const emptyManual: ManualSection = {
    owner: 'manual', instruments: [], observed_at: sampleTime, holdings: [], residuals: [],
};

export const manual: ManualSection = {
    ...emptyManual,
    instruments: [sampleBot.pair], watchlist: [sampleBot.pair],
    account: { wallet: 2500, available: 2000, unrealized_pnl: 12.5, margin_policy: 'cross' },
};

export const quote: ManualQuote = {
    instrument_id: sampleBot.pair, tradable: true, refusal: null, price: 125, mark_price: 125,
    funding_rate: null, next_funding_at: null, price_precision: 2, min_quantity: 0.01,
    min_notional: 5, leverage: 2, leverage_fixed_by: null, declared_by: [], strategy_positions: [], strategy_net: null,
};

export const manualChartCapabilities = {
    version: 1,
    timeframes: [
        { id: '15m', label: '15m', supported: true, interval_kind: 'fixed' },
        { id: '1h', label: '1h', supported: true, interval_kind: 'fixed' },
    ],
    indicators: [],
    limits: { instances: 8, series: 16, window_bars: 5000 },
};
export const manualChartPage = {
    candles, next_before: null, has_more: false, boundary_reason: 'start',
};
