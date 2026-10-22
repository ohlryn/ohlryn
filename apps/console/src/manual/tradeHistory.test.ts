import { expect, it } from 'vitest';
import { mapManualFills } from './tradeHistory';
import type { ManualFill } from '../types';

const fill = (id: string, at: number, effect: ManualFill['effect'] = 'open'): ManualFill => ({
    id, position_id: 1, instrument_id: 'SOL', at: new Date(at * 1000).toISOString(),
    side: 'long', effect, price: 100, quantity: 2, realized_pnl: null,
});
it('groups actual fills by containing candle without snapping missing or out-of-range fills', () => {
    const candles = [100, 200, 400].map(time => ({ time, open: 100, high: 101, low: 99, close: 100, volume: 1 }));
    const first = fill('1', 110), second = fill('2', 110, 'add');
    const groups = mapManualFills([fill('before', 99), second, first, first, fill('gap', 350), fill('after', 500), {...fill('bad', 120),price:NaN}], candles, 100, '100s', 'SOL');
    expect(groups).toHaveLength(1);
    expect(groups[0].time).toBe(100);
    expect(groups[0].fills.map(row => row.id)).toEqual(['1', '2']);
    expect(groups[0].marker.text).toBe('2 fills');
});
it('maps month boundaries, short reductions and symbol selection using the recorded fill values', () => {
    const feb = Date.UTC(2026, 1, 1)/1000, mar = Date.UTC(2026, 2, 1)/1000;
    const candle = {time:feb,open:100,high:101,low:99,close:100,volume:1};
    const reduction = {...fill('s',mar-1,'reduce'),side:'short' as const,price:98,realized_pnl:4};
    const groups = mapManualFills([reduction,{...fill('x',feb),instrument_id:'BTC'},fill('outside',mar)], [candle],0,'1M','SOL');
    expect(groups).toHaveLength(1);
    expect(groups[0].fills[0]).toEqual(reduction);
    expect(groups[0].marker).toMatchObject({shape:'arrowUp',text:'REDUCE S',color:'#22c55e'});
});
