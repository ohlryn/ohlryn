import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ReferenceSummary } from './ReferenceSummary';
import type { RiskStatus } from '../types';

const reference = {
    strategy_id: 'grid', enabled: false, drawdown_pct: null,
    availability: { runtime: 'available', reference: 'available' },
    reference_drawdown_pct: -3.25, reference_trade_count: 12, reference_equity: 1080,
    ref_data_end: '2026-09-21T01:00:00Z', ref_generated_at: '2026-09-21T01:05:00Z',
} as RiskStatus;

describe('ReferenceSummary', () => {
    it('shows historical performance with risk disabled and labels both data times', () => {
        render(<ReferenceSummary status={reference} />);
        expect(screen.getByText('Backtest MDD: -3.25%')).toBeInTheDocument();
        expect(screen.getByText('Trades: 12')).toBeInTheDocument();
        expect(screen.getByText(/Data through:.*Generated:/)).toBeInTheDocument();
    });
    it('hides rejected performance even when a payload still contains numbers', () => {
        render(<ReferenceSummary status={{ ...reference, availability: { runtime: 'available', reference: 'stale' }, reference_reason: 'reference-data-stale' }} />);
        expect(screen.getByText(/reference-data-stale/)).toBeInTheDocument();
        expect(screen.queryByText(/Backtest MDD:/)).not.toBeInTheDocument();
        expect(screen.queryByText('Trades: 12')).not.toBeInTheDocument();
    });
});
