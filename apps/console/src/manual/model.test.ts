import { describe, expect, it } from 'vitest';
import type { EntryBlock, ManualExitLevel, ManualQuote } from '../types';
import { estimatedLiquidation, figures, levelSteps, reduceCloses, levelsForOrder, netPnl, newLevel, onItsSide, refusal, stopRisk, wouldFireNow, exitPnl, exitEstimates, draftPnl, type TicketState } from './model';

describe('per-exit estimated PnL', () => {
    it('counts Full as the remainder independently for TP and SL without leverage', () => {
        const levels = [{role:'tp' as const,price:110,quantity:1},{role:'tp' as const,price:120,quantity:null},{role:'sl' as const,price:95,quantity:2},{role:'sl' as const,price:90,quantity:null}];
        expect(exitEstimates('long',100,4,levels)).toEqual([{quantity:1,pnl:10},{quantity:3,pnl:60},{quantity:2,pnl:-10},{quantity:2,pnl:-20}]);
        expect(exitPnl('short',100,90,1.5)).toBe(15);
        expect(exitPnl('short',100,105,2)).toBe(-10);
    });
    it.each([null,0,-1,NaN,Infinity])('unknown/invalid entry %s is not a zero estimate', entry => expect(exitPnl('long',entry,110,1)).toBeNull());
    it('clips fixed coverage nearest entry first and leaves no imaginary Full coverage', () => {
        expect(exitEstimates('long',100,2,[{role:'sl',price:90,quantity:2},{role:'sl',price:95,quantity:1},{role:'sl',price:85,quantity:null}])).toEqual([{quantity:1,pnl:-10},{quantity:1,pnl:-5},{quantity:0,pnl:null}]);
    });
    it('hides estimates for new-entry levels the directional submission guard would reject', () => {
        const state=ticket({price:'100',size:'1',tpsl:true,levels:[{...newLevel('sl'),price:'95'},{...newLevel('tp'),price:'90'}]});
        expect(draftPnl(state,null).estimates[1].pnl).toBeNull();
        expect(draftPnl({...state,levels:[{...newLevel('sl'),price:'105'}]},null,true).estimates[0].pnl).toBeNull();
        expect(draftPnl({...state,side:'long',levels:[{...newLevel('tp'),price:'100'}]},null).estimates[0].pnl).toBeNull();
        expect(exitPnl('long',100,105,1)).toBe(5); // A held SL may legitimately lock profit.
    });
    it('sizes new-entry estimates from notional and labels the same inferred side as SL risk', () => {
        const state=ticket({unit:'usdt',size:'1000',price:'100',leverage:20,tpsl:true,levels:[{...newLevel('tp',false,25),price:'110'},{...newLevel('tp'),price:'120'},{...newLevel('sl'),price:'95'}]});
        expect(draftPnl(state,null).side).toBe('long');
        expect(draftPnl(state,null).estimates.map(item=>item.pnl)).toEqual([25,150,-50]);
        expect(draftPnl({...state,side:'short',levels:[{...newLevel('tp'),price:'90'}]},null).estimates[0].pnl).toBe(100);
        expect(draftPnl({...state,size:''},null).estimates[0].pnl).toBeNull();
        expect(draftPnl({...state,levels:[{...newLevel('tp',false,110),price:'110'}]},null).estimates[0].pnl).toBeNull();
    });
});

const ticket = (overrides: Partial<TicketState> = {}): TicketState => ({
    side: null, orderType: 'limit', price: '100', size: '2', unit: 'base', leverage: 5, tpsl: false, levels: [], ...overrides,
});

const quote = (overrides: Partial<ManualQuote> = {}): ManualQuote => ({
    instrument_id: 'SOL/USDT:USDT', tradable: true, refusal: null, price: 100, mark_price: 100, funding_rate: null,
    next_funding_at: null, price_precision: 2, min_quantity: 0.1, min_notional: 5, leverage: null, leverage_fixed_by: null,
    declared_by: [], strategy_positions: [], strategy_net: null, ...overrides,
});

const block = (overrides: Partial<EntryBlock> = {}): EntryBlock => ({
    block_id: 1, scope: 'bot', target: null, starts_at: '2026-10-14T00:00:00Z', ends_at: null, cancel_pending: false,
    include_operator: true, reason: 'CPI', created_at: '2026-10-14T00:00:00Z', requested_by: 'console', lifted_at: null,
    lift_reason: null, cancelled_at: null, status: 'active', ...overrides,
});

describe('stopRisk', () => {
    it('고정 SL이 진입가에 가까운 것부터 수량을 갖고 Full은 남은 수량만 진다', () => {
        // 진입 100, 4개: 고정 1개 @95(먼 쪽), Full @98(가까운 쪽). 서버 plan과 같이 고정이 먼저 1개를 갖는다.
        const risk = stopRisk('long', 100, 4, [{ price: 98, full: true, quantity: 0 }, { price: 95, full: false, quantity: 1 }]);
        expect(risk).toEqual({ amount: 5 * 1 + 2 * 3, coverage: 1 });
    });

    it('고정 SL 합이 보유보다 크면 먼 것이 줄고, 숏의 이익 잠금은 음수다', () => {
        const risk = stopRisk('short', 100, 2, [{ price: 103, full: false, quantity: 1.5 }, { price: 99, full: false, quantity: 1.5 }]);
        // 가까운 99가 1.5(이익 -1.5), 먼 103이 남은 0.5(손실 1.5).
        expect(risk?.amount).toBeCloseTo(-1.5 + 1.5);
        expect(risk?.coverage).toBe(1);
    });

    it('일부만 덮으면 coverage가 그만큼이고 SL이 없으면 null이다', () => {
        expect(stopRisk('long', 100, 4, [{ price: 90, full: false, quantity: 1 }])).toEqual({ amount: 10, coverage: 0.25 });
        expect(stopRisk('long', 100, 4, [])).toBeNull();
    });
});

describe('figures', () => {
    it('USDT 단위는 지정가로 수량을 환산하고 최대 수량은 가용 증거금과 레버리지로 정한다', () => {
        const now = figures(ticket({ unit: 'usdt', size: '500' }), 90, 200);
        expect(now).toEqual({ price: 100, quantity: 5, notional: 500, margin: 100, max: 10 });
    });

    it('시장가는 마지막 가격으로 잰다', () => {
        expect(figures(ticket({ orderType: 'market', price: '' }), 50, null).notional).toBe(100);
    });
});

describe('refusal', () => {
    const at = (overrides: Partial<TicketState> = {}, q: ManualQuote | null = quote(), available: number | null = 1000, blocks: EntryBlock[] = []) => {
        const t = ticket(overrides);
        return refusal('long', t, figures(t, 100, available), q, available, blocks, 'SOL/USDT:USDT');
    };

    it('운영자까지 덮는 금지가 이 종목에 걸리면 먼저 거절한다', () => {
        expect(at({}, quote(), 1000, [block()])).toMatch(/Entries are blocked until lifted \(CPI\)/);
        expect(at({}, quote(), 1000, [block({ include_operator: false })])).toBeNull();
        expect(at({}, quote(), 1000, [block({ scope: 'instrument', target: 'BTC/USDT:USDT' })])).toBeNull();
    });

    it('거래소 최소 수량·명목가와 가용 증거금을 넘지 못하면 거절한다', () => {
        expect(at({ size: '0.05' })).toMatch(/minimum of 0.1 SOL/);
        expect(at({ size: '0.1', price: '10' }, quote({ min_quantity: null }))).toMatch(/minimum order value of 5 USDT/);
        expect(at({ size: '100' }, quote(), 100)).toBe('Not enough available margin');
    });

    it('TP/SL은 진입가의 제 쪽에 있어야 하고 고정 크기 합은 100%를 넘지 못한다', () => {
        const sl = { ...newLevel('sl'), price: '105' };
        expect(at({ tpsl: true, levels: [sl] })).toBe('For a long, stop loss goes below the entry');
        const tps = [{ ...newLevel('tp', false, 60), price: '110' }, { ...newLevel('tp', false, 50), price: '120' }];
        expect(at({ tpsl: true, levels: tps })).toMatch(/TP sizes add up to 110%/);
        expect(at({ tpsl: true, levels: [{ ...newLevel('tp', false, 60), price: '110' }, { ...newLevel('sl'), price: '95' }] })).toBeNull();
    });
});

describe('levels', () => {
    it('주문에 싣는 단계는 가격이 있는 것만, SL은 시장가, 100% 미만만 size를 단다', () => {
        expect(levelsForOrder([
            { ...newLevel('tp', false, 40), price: '110' },
            { ...newLevel('sl'), price: '95', kind: 'limit' },
            { ...newLevel('tp'), price: '' },
        ])).toEqual([
            { role: 'tp', kind: 'limit', price: 110, size: 0.4 },
            { role: 'sl', kind: 'market', price: 95 },
        ]);
    });

    it('제 쪽 판정과 즉시 발동 판정은 방향을 따른다', () => {
        expect(onItsSide('short', 'tp', 100, 90)).toBe(true);
        expect(onItsSide('short', 'sl', 100, 90)).toBe(false);
        expect(wouldFireNow('long', 'sl', 100, 101)).toBe(true);
        expect(wouldFireNow('long', 'tp', 100, 99)).toBe(true);
        expect(wouldFireNow('long', 'tp', 100, 101)).toBe(false);
        expect(wouldFireNow('long', 'sl', 100, 100)).toBe(true);
        expect(wouldFireNow('short', 'sl', 100, 100)).toBe(true);
    });

    it('추정 청산가는 증거금과 가용 금액이 버티는 만큼 떨어진 가격이다', () => {
        expect(estimatedLiquidation('long', 100, 2, 40, 60)).toBe(50);
        expect(estimatedLiquidation('short', 100, 2, 40, 60)).toBe(150);
        expect(estimatedLiquidation('long', 100, 2, 400, 600)).toBeNull();
    });
});

describe('netPnl', () => {
    it('수수료와 낸 펀딩은 빼고 받은 펀딩은 더한다(양수가 낸 비용)', () => {
        expect(netPnl({ unrealized_pnl: 10, fees: 1, funding_fee: 0.5 })).toBe(8.5);
        expect(netPnl({ unrealized_pnl: 10, fees: 1, funding_fee: -0.5 })).toBe(9.5);
        expect(netPnl({ unrealized_pnl: null, fees: 1, funding_fee: 0 })).toBeNull();
    });
});

describe('levelSteps', () => {
    const level = (exit_id: string, role: 'tp' | 'sl', price: number, quantity: number | null): ManualExitLevel => ({
        exit_id, role, kind: role === 'tp' ? 'limit' : 'market', price, quantity, client_order_id: null, refused: null,
        created_at: null, updated_at: null, covers: quantity ?? 4, order_status: null, reduce_only: true, locks_profit: false,
    });
    const edit = (exit_id: string | undefined, role: 'tp' | 'sl', price: number, pct: number | 'full') => ({
        exit_id, role, kind: role === 'tp' ? ('limit' as const) : ('market' as const), price: String(price), full: pct === 'full', pct: String(pct === 'full' ? 100 : pct),
    });

    it('두 SL의 몫을 맞바꾸면 줄이는 쪽을 먼저 보내 합이 보유를 넘는 순간이 없다', () => {
        const steps = levelSteps(
            [level('a', 'sl', 95, 2.8), level('b', 'sl', 90, 1.2)],
            [edit('b', 'sl', 90, 70), edit('a', 'sl', 95, 30)],
            4,
        );
        expect(steps.map(step => (step.op === 'set' ? `${step.exit_id}:${step.size}` : `-${step.exit_id}`))).toEqual(['a:0.3', 'b:0.7']);
    });

    it('SL을 새것으로 바꾸면 새것이 들어갈 자리가 있을 때 먼저 걸고 옛것을 나중에 지운다', () => {
        const steps = levelSteps([level('old', 'sl', 95, 2)], [edit(undefined, 'sl', 94, 50)], 4);
        expect(steps).toEqual([
            { op: 'set', role: 'sl', kind: 'market', price: 94, size: 0.5 },
            { op: 'remove', exit_id: 'old' },
        ]);
    });

    it('Full을 Full로 바꾸면 둘이 같이 있을 수 없으니 지운 뒤 건다', () => {
        const steps = levelSteps([level('old', 'sl', 95, null)], [edit(undefined, 'sl', 94, 'full')], 4);
        expect(steps).toEqual([
            { op: 'remove', exit_id: 'old' },
            { op: 'set', role: 'sl', kind: 'market', price: 94 },
        ]);
    });

    it('그대로인 단계는 보내지 않고, 봇이 더는 갖고 있지 않은 id는 새 단계로 보낸다', () => {
        const steps = levelSteps([level('keep', 'tp', 120, null)], [edit('keep', 'tp', 120, 'full'), edit('gone', 'sl', 90, 'full')], 4);
        expect(steps).toEqual([{ op: 'set', role: 'sl', kind: 'market', price: 90 }]);
    });

    it('Full을 비율로 바꾸는 것은 고정 몫을 늘리는 변경이라 줄이기 뒤에 보낸다', () => {
        const swap = levelSteps(
            [level('a', 'sl', 95, null), level('b', 'sl', 90, 2.4)],
            [edit('a', 'sl', 95, 50), edit('b', 'sl', 90, 50)],
            4,
        );
        expect(swap.map(step => (step.op === 'set' ? `${step.exit_id}:${step.size}` : `-${step.exit_id}`))).toEqual(['b:0.5', 'a:0.5']);

        const drop = levelSteps([level('a', 'sl', 95, null), level('b', 'sl', 90, 2.4)], [edit('a', 'sl', 95, 50)], 4);
        expect(drop.map(step => (step.op === 'set' ? `${step.exit_id}:${step.size}` : `-${step.exit_id}`))).toEqual(['-b', 'a:0.5']);
    });

    it('TP의 Full과 비율을 맞바꾸면 Full 자리를 먼저 비운다', () => {
        const steps = levelSteps(
            [level('f', 'tp', 110, 1.6), level('F', 'tp', 120, null)],
            [edit('f', 'tp', 110, 'full'), edit('F', 'tp', 120, 40)],
            4,
        );
        expect(steps.map(step => (step.op === 'set' ? `${step.exit_id}:${step.size ?? 'full'}` : `-${step.exit_id}`))).toEqual(['F:0.4', 'f:full']);
    });

    it('TP는 SL보다 먼저 지운다', () => {
        const steps = levelSteps([level('t', 'tp', 120, null), level('s', 'sl', 90, null)], [edit(undefined, 'sl', 92, 'full')], 4);
        expect(steps.map(step => step.op)).toEqual(['remove', 'remove', 'set']);
        expect(steps[0]).toEqual({ op: 'remove', exit_id: 't' });
    });
});

describe('reduceCloses', () => {
    it('남는 양이 거래소 최소 수량·금액보다 작으면 전량 청산이다(2026-10-14 paper: LINK 2 중 1 감소가 전량 청산)', () => {
        expect(reduceCloses(1, 2, 12.95, 0.01, 20)).toBe(true);
        // 1.6 × 12.95 = 20.7: over the minimum, but inside the bot's 10% headroom (paper run, same day).
        expect(reduceCloses(0.4, 2, 12.95, 0.01, 20)).toBe(true);
        expect(reduceCloses(0.2, 2, 12.95, 0.01, 20)).toBe(false);
        expect(reduceCloses(1.995, 2, 12.95, 0.01, null)).toBe(true);
        expect(reduceCloses(2, 2, null, null, null)).toBe(true);
        expect(reduceCloses(1, 2, null, null, 20)).toBe(false);
    });
});


it('does not report net PnL when venue fees are unconfirmed',()=>{
    expect(netPnl({unrealized_pnl:10,fees:0,funding_fee:0,fees_confirmed:false})).toBeNull();
    expect(netPnl({unrealized_pnl:10,fees:1,funding_fee:0,fees_confirmed:true})).toBe(9);
});
