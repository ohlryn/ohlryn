import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { RiskBadge } from './RiskBadge';
import type { RiskStatus } from '../types';

const baseStatus: RiskStatus = {
    strategy_id: 'paxg_bo',
    enabled: true,
    state: 'normal',
    scale: 1,
    drawdown_pct: 0,
    equity: 1000,
    peak: 1000,
    has_reference: false,
    has_simulated: false,
    reference_trade_count: 0,
    missed_trade_count: 0,
    missed_trades: [],
    defensive_trade_count: 0,
    ref_data_end: null,
    ref_generated_at: null,
    defensive_trigger_pct: null,
    cb_trigger_pct: null,
    cb_resume_pct: null,
};

describe('RiskBadge', () => {
    it('shows reconcile halt before reference state', () => {
        // reference가 없어도 reconcile halt가 더 중요한 운영 상태로 표시된다.
        render(<RiskBadge status={{ ...baseStatus, reconcile_status: 'halted', ensemble_residual: 0.5 }} />);

        expect(screen.getByText('Reconcile Halt')).toBeInTheDocument();
        expect(screen.getByTitle('Reconcile halted | Residual: 0.5')).toBeInTheDocument();
    });

    it('shows residual state before normal risk state', () => {
        // residual만 있는 상태도 normal/no-ref보다 먼저 보인다.
        render(<RiskBadge status={{ ...baseStatus, has_reference: true, reconcile_status: 'residual', ensemble_residual: -0.25 }} />);

        expect(screen.getByText('Residual')).toBeInTheDocument();
        expect(screen.getByTitle('Unattributed residual: -0.25')).toBeInTheDocument();
    });
});

it('does not call an unavailable runtime normal even when a reference exists', () => {
    render(<RiskBadge status={{ ...baseStatus, has_reference: true, state: 'unavailable', enabled: null, drawdown_pct: null, scale: null }} />);
    expect(screen.getByText('Unavailable')).toBeInTheDocument();
    expect(screen.queryByText('Normal')).not.toBeInTheDocument();
});

it('keeps canonical percentage units in the tooltip', () => {
    render(<RiskBadge status={{ ...baseStatus, has_reference: true, state: 'defensive', drawdown_pct: -12.5, scale: 0.5 }} />);
    expect(screen.getByTitle('MDD: -12.5% | Scale: 0.5x | Defensive: 0')).toBeInTheDocument();
});
