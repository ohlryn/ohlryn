import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { BotCard } from './BotCard';
import type { BotStatusWithConnection } from '../store/botStore';

const bot = (overrides: Partial<BotStatusWithConnection> = {}): BotStatusWithConnection => ({
    pair: 'BTC/USDT:USDT',
    timeframe: '1h',
    strategy_name: 'Momentum',
    config_name: 'momentum',
    is_running: true,
    exchange: 'binance',
    last_updated: null,
    current_price: null,
    price_precision: 2,
    connectionId: 'local',
    connectionName: 'local',
    ...overrides,
} as BotStatusWithConnection);

describe('BotCard', () => {
    it('marks a paper run so it is never read as the account', () => {
        render(<BotCard bot={bot({ order_mode: 'paper' })} />);

        expect(screen.getByText('Paper')).toBeInTheDocument();
    });

    it.each(['enabled', 'disabled', undefined] as const)('shows no paper badge for %s', (mode) => {
        render(<BotCard bot={bot({ order_mode: mode })} />);

        expect(screen.queryByText('Paper')).not.toBeInTheDocument();
    });
});
