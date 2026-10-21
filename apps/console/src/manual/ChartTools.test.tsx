import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import { ChartTools } from './ChartTools';
import type { ChartCapabilities, ChartSetting } from '../types';

const capabilities: ChartCapabilities = {
    version: 1,
    timeframes: [
        { id: '1h', label: '1h', supported: true, interval_kind: 'fixed' },
        {
            id: '10m',
            label: '10m',
            supported: false,
            reason: 'Venue does not serve 10m',
            interval_kind: 'fixed',
        },
    ],
    indicators: [
        {
            id: 'bollinger_bands',
            params: [
                {
                    name: 'multiplier',
                    type: 'number',
                    default: 2,
                    min: 0.01,
                    max: 10,
                },
            ],
            outputs: ['upper', 'middle', 'lower'].map((column) => ({
                column,
                pane: 'main',
                style: 'line',
            })),
            default_pane: 'main',
            warmup: 'bounded_seed',
        },
    ],
    limits: { instances: 10, series: 100, window_bars: 5000 },
};

it('edits fractional parameters only on Apply and toggles each output independently', async () => {
    const save = vi.fn();
    const base = {
        capabilities,
        timeframe: '1h',
        onTimeframe: vi.fn(),
        settings: [] as ChartSetting[],
        onSettings: save,
        unavailable: false,
    };
    const view = render(<ChartTools {...base} />);
    await userEvent.click(
        screen.getByRole('button', { name: 'Indicators' }),
    );
    await userEvent.click(
        screen.getByRole('button', { name: 'bollinger bands' }),
    );
    await userEvent.clear(screen.getByLabelText('multiplier'));
    await userEvent.type(screen.getByLabelText('multiplier'), '2.5');
    expect(save).not.toHaveBeenCalled();
    await userEvent.click(
        screen.getByRole('button', { name: 'Apply' }),
    );
    const [setting] = save.mock.calls.at(-1)![0] as ChartSetting[];
    expect(setting.params.multiplier).toBe(2.5);
    view.rerender(<ChartTools {...base} settings={[setting]} />);
    await userEvent.click(
        screen.getByRole('checkbox', { name: 'upper' }),
    );
    const [hidden] = save.mock.calls.at(-1)![0] as ChartSetting[];
    view.rerender(
        <ChartTools
            {...base}
            settings={[{ ...hidden, hiddenColumns: ['upper', 'lower'] }]}
        />,
    );
    await userEvent.click(
        screen.getByRole('checkbox', { name: 'lower' }),
    );
    expect(save.mock.calls.at(-1)![0][0].hiddenColumns).toEqual(['upper']);
});

it('only enables server-confirmed timeframes and exposes the unsupported reason', async () => {
    render(
        <ChartTools
            capabilities={capabilities}
            timeframe="1h"
            onTimeframe={vi.fn()}
            settings={[]}
            onSettings={vi.fn()}
            unavailable={false}
        />,
    );
    await userEvent.click(screen.getByLabelText('More timeframes'));
    expect(
        screen.getByRole('button', { name: /10m Venue does not serve 10m/ }),
    ).toBeDisabled();
});
