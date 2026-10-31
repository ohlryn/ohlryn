import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ManualExitLevel, ManualHolding, ManualOrder, ManualQuote, ManualSection } from '../types';
import { ManualTrading } from './ManualTrading';
import type { OrderChange, OrderMove } from './ManualChart';

const api = vi.hoisted(() => ({
    getManualChartCapabilities: vi.fn().mockRejectedValue({response:{status:404}}),
    getManualChartPage: vi.fn(),
    getManualChartFills: vi.fn().mockResolvedValue({status:'ready',fills:[],truncated:false,omitted:0}),
    getManualChartIndicators: vi.fn(),
    getManual: vi.fn(),
    getEntryBlocks: vi.fn(),
    getManualQuote: vi.fn(),
    getManualCandles: vi.fn(),
    getManualHistory: vi.fn(),
    getManualRisk: vi.fn(),
    searchManualInstruments: vi.fn(),
    sendManualOrder: vi.fn(),
    cancelManualOrder: vi.fn(),
    setManualExit: vi.fn(),
    removeManualExit: vi.fn(),
    cancelVenueExit: vi.fn(),
    cancelAccountOrder: vi.fn(),
    getAccountOrderPage: vi.fn().mockResolvedValue({status:'ready',orders:[],next_cursor:null}),
    watchInstrument: vi.fn(),
    adoptResidual: vi.fn(),
    releaseManual: vi.fn(),
}));
vi.mock('../services/api', () => api);

vi.mock('../store/connectionStore', () => {
    const state = { connections: [{ id: 'conn-1', name: 'redacted_7a6a475244eadee5', url: 'http://localhost:8000' }] };
    return { useConnectionStore: (selector: (value: typeof state) => unknown) => selector(state) };
});

const bots = vi.hoisted(() => ({ state: { bots: [] as unknown[], fetchBots: vi.fn() } }));
vi.mock('../store/botStore', () => ({
    useBotStore: (selector: (value: typeof bots.state) => unknown) => selector(bots.state),
}));

// The chart draws on a canvas; the stub hands its callbacks to the test.
const chart = vi.hoisted(() => ({ props: null as null | Record<string, unknown> }));
vi.mock('./ManualChart', () => ({
    ManualChart: (props: Record<string, unknown>) => {
        chart.props = props;
        return <div data-testid="chart">{String(props.instrument)}<button onClick={() => (props.onLevel as (role: string, price: number) => void)('sl', 94)}>Pick SL 94</button><button onClick={() => (props.onLevel as (role: string, price: number) => void)('tp', 110)}>Pick TP 110</button><button onClick={() => (props.onLevel as (role: string, price: number, source: {exitId:string}) => void)('tp',95,{exitId:'tp-1'})}>Edit TP 95</button></div>;
    },
}));

const holding: ManualHolding = {
    position_id: 12, instrument_id: 'SOL/USDT:USDT', side: 'long', amount: 4, average_price: 100, leverage: 3,
    mark_price: 101, unrealized_pnl: 4, fees: 0, funding_fee: 0, source: 'dashboard', opened_at: '2026-10-14T00:00:00Z',
    updated_at: '2026-10-14T00:00:00Z', strategies: 0, plain_exits: false,
    risk: { amount: 20, coverage: 1, pct_capital: 0.02, pct_equity: 0.02 },
    exits: [{
        exit_id: 'sl-1', role: 'sl', kind: 'market', price: 95, quantity: null, client_order_id: 'ex1', refused: null,
        created_at: null, updated_at: null, covers: 4, order_status: 'NEW', reduce_only: true, locks_profit: false,
    }],
};

const restingOrder: ManualOrder = {
    client_order_id: 'oh1_a', instrument_id: 'SOL/USDT:USDT', side: 'buy', order_type: 'limit', price: 90, amount: 2, filled: 0,
    status: 'NEW', risk: null, created_at: '2026-10-14T00:00:00Z', exits: [{ role: 'sl', kind: 'market', price: 85, fraction: null }],
};

const section = (overrides: Partial<ManualSection> = {}): ManualSection => ({
    owner: 'manual', instruments: ['BTC/USDT:USDT'], observed_at: '2026-10-14T00:00:00Z',
    account: { wallet: 1000, available: 800, unrealized_pnl: 4, margin_policy: 'cross' },
    holdings: [holding], orders: [restingOrder], residuals: [], watchlist: ['ETH/USDT:USDT'], ...overrides,
});

const quote = (instrument: string, overrides: Partial<ManualQuote> = {}): ManualQuote => ({
    instrument_id: instrument, tradable: true, refusal: null, price: 100, mark_price: 100, funding_rate: 0.0001,
    next_funding_at: null, price_precision: 2, min_quantity: 0.01, min_notional: 5, leverage: 3, leverage_fixed_by: 'manual_holding',
    declared_by: [], strategy_positions: [], strategy_net: null, ...overrides,
});

const renderAt = (path = '/manual/conn-1') => render(
    <MemoryRouter initialEntries={[path]}>
        <Routes><Route path="/manual/:connectionId" element={<ManualTrading />} /></Routes>
    </MemoryRouter>,
);

describe('ManualTrading', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        chart.props = null;
        api.getManual.mockResolvedValue(section());
        api.getEntryBlocks.mockResolvedValue([]);
        api.getManualQuote.mockImplementation((_c: unknown, instrument: string) => Promise.resolve(quote(instrument)));
        api.getManualCandles.mockResolvedValue([]);
        api.getManualHistory.mockResolvedValue([]);
        api.sendManualOrder.mockResolvedValue({ result: { outcomes: [{ client_order_id: 'oh1_b' }] } });
        api.cancelManualOrder.mockResolvedValue({});
        api.cancelVenueExit.mockResolvedValue({});
        api.cancelAccountOrder.mockResolvedValue({});
        api.adoptResidual.mockResolvedValue({});
        api.setManualExit.mockResolvedValue({});
    });

    it('shows mixed origins without guessing legacy authorship from its entry tag', async () => {
        api.getManual.mockResolvedValue(section({holdings:[{...holding,origins:['manual_tab','venue_external']}]}));
        renderAt();
        expect(await screen.findByText('Mixed · Manual tab / Exchange external')).toBeInTheDocument();
        expect(api.sendManualOrder).not.toHaveBeenCalled();
    });

    it('shows original fill sources and unknown fees in closed position history', async () => {
        api.getManualRisk.mockResolvedValue([]);
        api.getManualHistory.mockResolvedValue([{position_id:12,instrument_id:holding.instrument_id,side:'long',opened_at:holding.opened_at,closed_at:holding.updated_at,closed_by:'venue_app',max_risk_pct_capital:null,events:0,origins:['manual_tab','venue_external'],realized_pnl:10,fees:null,fills:[{timestamp:holding.updated_at,position_effect:'CLOSE',amount:1,avg_price:110,provenance:{origin:'venue_external'},fees:null}]}]);
        renderAt();
        await userEvent.click(await screen.findByRole('tab',{name:/Position History/}));
        await userEvent.click(await screen.findByText('details'));
        const dialog=screen.getByRole('dialog');
        expect(dialog).toHaveTextContent('Mixed · Manual tab / Exchange external');
        expect(dialog).toHaveTextContent('Unconfirmed');
        expect(within(dialog).getByRole('region',{name:'Position executions'})).toHaveTextContent('Exchange external');
    });

    it('cancels the exact venue TP only after confirmation', async () => {
        const external: ManualExitLevel = {...holding.exits[0],source:'venue',exit_id:'venue:5501',venue_order_id:'5501',client_order_id:'venue-app',role:'tp',price:120};
        api.getManual.mockResolvedValue(section({holdings:[{...holding,exits:[external]}]}));
        renderAt();
        await userEvent.click(await screen.findByRole('button',{name:'Cancel venue TP 120.00'}));
        expect(api.cancelVenueExit).not.toHaveBeenCalled();
        await userEvent.click(within(screen.getByRole('dialog',{name:'Confirm'})).getByRole('button',{name:'Cancel TP'}));
        await waitFor(()=>expect(api.cancelVenueExit).toHaveBeenCalledWith(expect.anything(),holding.instrument_id,external));
        expect(api.removeManualExit).not.toHaveBeenCalled();
    });

    it('closes only the manual holding from the chart after confirmation', async () => {
        renderAt();await screen.findByTestId('chart');
        act(()=>{(chart.props?.onClosePosition as ()=>void)();});
        expect(api.sendManualOrder).not.toHaveBeenCalled();
        await userEvent.click(within(screen.getByRole('dialog',{name:'Confirm'})).getByRole('button',{name:'Close position'}));
        await waitFor(()=>expect(api.sendManualOrder).toHaveBeenCalledExactlyOnceWith(expect.anything(),holding.instrument_id,{action:'close_position'}));
    });

    it('rejects a TP changed since its X opened the confirmation', async () => {
        const external: ManualExitLevel={...holding.exits[0],source:'venue',exit_id:'venue:tp',venue_order_id:'tp',role:'tp',quantity:1,price:120,cancel_fingerprint:'reviewed'};
        const observed=section({holdings:[{...holding,exits:[external]}]});
        api.getManual.mockResolvedValue(observed);
        renderAt();
        await userEvent.click(await screen.findByRole('button',{name:'Cancel venue TP 120.00'}));
        observed.holdings[0]={...observed.holdings[0],exits:[{...external,quantity:0.5,cancel_fingerprint:'changed'}]};
        await userEvent.click(within(screen.getByRole('dialog',{name:'Confirm'})).getByRole('button',{name:'Cancel TP'}));
        expect(await screen.findByRole('alert')).toHaveTextContent('position or order changed');
        expect(api.cancelVenueExit).not.toHaveBeenCalled();
    });

    it('cancels only the external order selected from its X after confirmation', async () => {
        const first={instrument_id:holding.instrument_id,venue_order_id:'first',client_order_id:'web_first',order_family:'ordinary',origin:'venue_external',owner:'manual',order_type:'LIMIT',side:'buy',status:'new',quantity:2,filled_quantity:0.5,price:90,average_price:0,updated_at:holding.updated_at,collection_path:'rest',parent_order_id:'',parent_client_order_id:'',actual_order_id:'',conditional_triggered:false,close_position:false,actions:[],cancel_fingerprint:'first'} as import('../types').AccountOrderObservation;
        const second={...first,venue_order_id:'second',client_order_id:'web_second',cancel_fingerprint:'second'};
        api.getManual.mockResolvedValue(section({account_orders:[first,second]}));
        renderAt();
        await userEvent.click(await screen.findByRole('tab',{name:/Open Orders/}));
        expect(screen.queryByText('No Active Orders')).not.toBeInTheDocument();
        await userEvent.click(screen.getByRole('button',{name:`Cancel selected LIMIT ${holding.instrument_id} second`}));
        expect(api.cancelAccountOrder).not.toHaveBeenCalled();
        const dialog=within(screen.getByRole('dialog',{name:'Confirm'}));
        expect(dialog.getByText('ordinary #second')).toBeInTheDocument();
        expect(dialog.getByText('1.5')).toBeInTheDocument();
        await userEvent.click(dialog.getByRole('button',{name:'Confirm cancellation'}));
        await waitFor(()=>expect(api.cancelAccountOrder).toHaveBeenCalledExactlyOnceWith(expect.anything(),second));
        expect(api.cancelManualOrder).not.toHaveBeenCalled();
        expect(api.getManual.mock.calls.length).toBeGreaterThan(1);
    });

    it('shows gross fixed-size TP estimates and their cost and one-way limitations', async () => {
        const tp:ManualExitLevel={...holding.exits[0],role:'tp',price:120,quantity:1,source:'venue'};
        api.getManual.mockResolvedValue(section({holdings:[{...holding,pnl_model:'linear',contract_multiplier:0.5,settlement_currency:'USDT',exits:[tp]}]}));
        renderAt();
        expect(await screen.findByText('Est. gross P&L +10.00 USDT')).toBeInTheDocument();
        expect(screen.getByText(/excluding fees, funding and slippage/)).toHaveTextContent('One-way positions net across owners');
    });

    it('reviews a sidebar order on another symbol without silently ignoring it', async () => {
        const other={...restingOrder,instrument_id:'ETH/USDT:USDT',client_order_id:'oh1_other'};
        api.getManual.mockResolvedValue(section({orders:[other]}));
        renderAt();
        await userEvent.click(await screen.findByRole('button',{name:'Cancel order'}));
        const dialog=within(screen.getByRole('dialog',{name:'Confirm'}));
        expect(dialog.getByRole('heading')).toHaveTextContent('ETH/USDT:USDT');
        expect(api.cancelManualOrder).not.toHaveBeenCalled();
        await userEvent.click(dialog.getByRole('button',{name:'Confirm cancellation'}));
        await waitFor(()=>expect(api.cancelManualOrder).toHaveBeenCalledExactlyOnceWith(expect.anything(),'oh1_other'));
    });

    it('cancels the holding named by its row and displays uncertain cancellation errors', async () => {
        const external: ManualExitLevel={...holding.exits[0],source:'venue',exit_id:'venue:eth',venue_order_id:'eth-tp',client_order_id:'eth-app',role:'tp',price:2500};
        const other: ManualHolding={...holding,position_id:13,instrument_id:'ETH/USDT:USDT',exits:[external]};
        api.getManual.mockResolvedValue(section({holdings:[holding,other]}));
        api.cancelVenueExit.mockRejectedValue(new Error('Cancellation uncertain; check venue'));
        renderAt();
        await userEvent.click(await screen.findByRole('button',{name:'Cancel venue TP 2,500.00'}));
        const confirm=within(screen.getByRole('dialog',{name:'Confirm'}));
        expect(confirm.getByText(/Cancel ETH\/USDT:USDT TP/)).toBeInTheDocument();
        await userEvent.click(confirm.getByRole('button',{name:'Cancel TP'}));
        await screen.findByText('Cancellation uncertain; check venue');
        expect(api.cancelVenueExit).toHaveBeenCalledWith(expect.anything(),other.instrument_id,external);
    });

    it('an explicit position source overrides an unfinished new-entry picker', async () => {
        renderAt();
        const ticket=within(await screen.findByLabelText('Manual order'));
        await userEvent.click(ticket.getByRole('checkbox',{name:'TP / SL'}));
        await userEvent.click(ticket.getByRole('button',{name:'Pick TP 1 on chart'}));
        act(()=>{(chart.props?.onLevel as (role:string,price:number,source:{position:true})=>void)('tp',110,{position:true});});
        const dialog=screen.getByRole('dialog',{name:'Edit TP / SL'});
        expect(dialog).toHaveTextContent('Position #12');
        expect(within(dialog).getByRole('button',{name:'Save level'})).toBeInTheDocument();
    });

    it('shows a chart close failure after confirmation', async () => {
        api.sendManualOrder.mockRejectedValue(new Error('Close could not be confirmed'));
        renderAt();await screen.findByTestId('chart');
        act(()=>{(chart.props?.onClosePosition as ()=>void)();});
        await userEvent.click(within(screen.getByRole('dialog',{name:'Confirm'})).getByRole('button',{name:'Close position'}));
        await screen.findByText('Close could not be confirmed');
    });

    it('shows venue exits read only and saves managed levels without canceling account orders', async () => {
        const venue: ManualExitLevel = { ...holding.exits[0], exit_id:'venue:tp', role:'tp', price:120, quantity:1, source:'venue' };
        const canceled: ManualExitLevel = { ...holding.exits[0], exit_id:'old-sl', price:93, order_status:'canceled' };
        api.getManual.mockResolvedValue(section({holdings:[{...holding,exits:[...holding.exits, venue, canceled]}]}));
        renderAt();
        await screen.findByText('Venue · account');
        expect(screen.queryByText('93.00')).not.toBeInTheDocument();
        await userEvent.click(screen.getByRole('button',{name:'Edit TP / SL'}));
        const dialog=screen.getByRole('dialog',{name:/Edit TP \/ SL levels/});
        expect(within(dialog).queryByDisplayValue('120')).not.toBeInTheDocument();
        await userEvent.click(within(dialog).getByRole('button',{name:'Save levels'}));
        await waitFor(()=>expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
        expect(api.removeManualExit).not.toHaveBeenCalled();
        expect(api.setManualExit).not.toHaveBeenCalled();
    });

    it('keeps history off until requested and reports truncated and unavailable history without disturbing orders', async () => {
        api.getManualCandles.mockResolvedValue([{time:100,open:100,high:101,low:99,close:100,volume:1}]);
        api.getManualChartFills.mockResolvedValue({status:'ready',fills:[],truncated:true,omitted:2});
        renderAt();
        await screen.findByTestId('chart');
        expect(api.getManualChartFills).not.toHaveBeenCalled();
        const toggle=screen.getByRole('button',{name:'Trade history'});
        await userEvent.click(toggle);
        await waitFor(()=>expect(screen.getByLabelText('Trade history status')).toHaveTextContent('Latest 1,000 fills only'));
        expect(screen.getByLabelText('Trade history status')).toHaveTextContent('2 incomplete records omitted');
        await userEvent.click(toggle);
        expect(screen.queryByLabelText('Trade history status')).not.toBeInTheDocument();
        api.getManualChartFills.mockRejectedValue({response:{status:404}});
        await userEvent.click(toggle);
        await waitFor(()=>expect(screen.getByLabelText('Trade history status')).toHaveTextContent('unavailable on this server'));
        expect(screen.getByTestId('chart')).toHaveTextContent('SOL/USDT:USDT');
        expect(api.sendManualOrder).not.toHaveBeenCalled();
        await userEvent.click(toggle);
        api.getManualChartFills.mockResolvedValue({status:'ready',fills:[],truncated:false,omitted:0});
    });

    it('처음 열면 보유 중인 종목을 보이고 ?sym=은 그 종목으로 연다', async () => {
        const first = renderAt();
        await waitFor(() => expect(screen.getByTestId('chart')).toHaveTextContent('SOL/USDT:USDT'));
        await waitFor(() => expect(api.getManualQuote).toHaveBeenCalledWith(expect.anything(), 'SOL/USDT:USDT'));
        first.unmount();

        renderAt('/manual/conn-1?sym=ETH%2FUSDT%3AUSDT');
        await waitFor(() => expect(screen.getByTestId('chart')).toHaveTextContent('ETH/USDT:USDT'));
    });

    it('레버리지가 잠긴 종목의 지정가 주문은 레버리지 없이 확인 뒤 보낸다', async () => {
        renderAt();
        const ticket = await screen.findByLabelText('Manual order');
        await userEvent.selectOptions(within(ticket).getByLabelText('Size unit'), 'base');
        await waitFor(() => expect(within(ticket).getByTitle('Leverage is fixed for this symbol')).toHaveTextContent('3x'));
        await userEvent.type(within(ticket).getByRole('textbox', { name: 'Limit price' }), '98');
        await userEvent.type(within(ticket).getByRole('textbox', { name: 'Size' }), '1');
        await userEvent.click(within(ticket).getByRole('button', { name: 'Buy / Long' }));
        expect(api.sendManualOrder).not.toHaveBeenCalled();
        await userEvent.click(within(ticket).getByRole('button', { name: 'Place order' }));

        expect(api.sendManualOrder).toHaveBeenCalledWith(expect.anything(), 'SOL/USDT:USDT', {
            action: 'manual_entry', side: 'long', amount: 1, order_type: 'limit', price: 98,
        });
    });

    it('레버리지를 고를 수 있는 종목은 고른 레버리지를 싣는다', async () => {
        api.getManual.mockResolvedValue(section({ holdings: [], orders: [] }));
        api.getManualQuote.mockImplementation((_c: unknown, instrument: string) => Promise.resolve(quote(instrument, { leverage: null, leverage_fixed_by: null })));
        renderAt();
        const ticket = await screen.findByLabelText('Manual order');
        await userEvent.selectOptions(within(ticket).getByLabelText('Size unit'), 'base');
        await waitFor(() => expect(screen.getByTestId('chart')).toHaveTextContent('ETH/USDT:USDT'));
        await userEvent.selectOptions(within(ticket).getByLabelText('Leverage'), '5');
        await userEvent.click(within(ticket).getByRole('button', { name: 'Market' }));
        await userEvent.type(within(ticket).getByRole('textbox', { name: 'Size' }), '0.5');
        await userEvent.click(within(ticket).getByRole('button', { name: 'Sell / Short' }));
        await userEvent.click(within(ticket).getByRole('button', { name: 'Place order' }));

        expect(api.sendManualOrder).toHaveBeenCalledWith(expect.anything(), 'ETH/USDT:USDT', {
            action: 'manual_entry', side: 'short', amount: 0.5, leverage: 5,
        });
    });

    it('주문 전 SL 손실과 계좌 비율은 입력을 따라 갱신되고 확인 단계에서도 유지된다', async () => {
        renderAt();
        const ticket = await screen.findByLabelText('Manual order');
        await userEvent.selectOptions(within(ticket).getByLabelText('Size unit'), 'base');
        const input = within(ticket);
        await userEvent.type(input.getByRole('textbox', { name: 'Limit price' }), '100');
        await userEvent.type(input.getByRole('textbox', { name: 'Size' }), '2');
        await userEvent.click(input.getByRole('checkbox', { name: 'TP / SL' }));
        await userEvent.type(input.getByLabelText('sl price 1'), '95');
        expect(input.getByText('with new entry')).toBeInTheDocument();

        const risk = within(input.getByRole('region', { name: 'SL risk preview' }));
        const value = (label: string) => risk.getByText(label).nextElementSibling;
        expect(value('Estimated loss at SL')).toHaveTextContent('10.00 USDT');
        expect(value('Wallet balance risk')).toHaveTextContent('1.00%');
        expect(value('Equity risk')).toHaveTextContent('1.00%');
        expect(api.sendManualOrder).not.toHaveBeenCalled();

        await userEvent.clear(input.getByLabelText('Limit price'));
        await userEvent.type(input.getByLabelText('Limit price'), '105');
        expect(value('Estimated loss at SL')).toHaveTextContent('20.00 USDT');
        await userEvent.clear(input.getByRole('textbox', { name: 'Size' }));
        await userEvent.type(input.getByRole('textbox', { name: 'Size' }), '3');
        expect(value('Estimated loss at SL')).toHaveTextContent('30.00 USDT');
        await userEvent.clear(input.getByLabelText('sl price 1'));
        await userEvent.type(input.getByLabelText('sl price 1'), '100');
        expect(value('Estimated loss at SL')).toHaveTextContent('15.00 USDT');
        expect(value('Wallet balance risk')).toHaveTextContent('1.50%');
        expect(value('Equity risk')).toHaveTextContent('1.49%');

        await userEvent.click(input.getByRole('button', { name: 'Buy / Long' }));
        expect(input.getByRole('button', { name: 'Place order' })).toBeEnabled();
        expect(value('Estimated loss at SL')).toHaveTextContent('15.00 USDT');
        expect(value('Wallet balance risk')).toHaveTextContent('1.50%');
        expect(value('Equity risk')).toHaveTextContent('1.49%');
        expect(api.sendManualOrder).not.toHaveBeenCalled();
    });

    it('보유 SL은 Full 기본이며 확인 후 기존 Full id를 갱신한다', async () => {
        renderAt();
        await userEvent.click(await screen.findByRole('button', { name: 'Pick SL 94' }));
        const dialog = screen.getByRole('dialog', { name: 'Edit TP / SL' });
        expect(dialog).toHaveTextContent('Position #12');
        expect(within(dialog).getByRole('button', { name: 'Full' })).toHaveAttribute('aria-pressed', 'true');
        expect(api.setManualExit).not.toHaveBeenCalled();
        await userEvent.click(within(dialog).getByRole('button', { name: 'Save level' }));
        await waitFor(() => expect(api.setManualExit).toHaveBeenCalledWith(expect.anything(), 'SOL/USDT:USDT', expect.objectContaining({exit_id: 'sl-1', role: 'sl', kind: 'market', price: 94})));
        expect(api.sendManualOrder).not.toHaveBeenCalled();
        expect(await screen.findByRole('status', { name: '' })).toHaveTextContent('SL request accepted');
    });

    it.each(['Cancel', 'Escape'])('수량 창에서 %s하면 주문을 보내지 않는다', async action => {
        renderAt();
        await userEvent.click(await screen.findByRole('button', { name: 'Pick SL 94' }));
        if (action === 'Cancel') await userEvent.click(within(screen.getByRole('dialog', {name:'Edit TP / SL'})).getByRole('button', {name:'Cancel'}));
        else await userEvent.keyboard('{Escape}');
        expect(screen.queryByRole('dialog', {name:'Edit TP / SL'})).not.toBeInTheDocument();
        expect(api.setManualExit).not.toHaveBeenCalled();
    });

    it('TP는 수량을 직접 정해야 하며 기초자산 일부 수량을 비율로 등록한다', async () => {
        renderAt();
        await userEvent.click(await screen.findByRole('button', { name: 'Pick TP 110' }));
        const dialog = within(screen.getByRole('dialog', {name:'Edit TP / SL'}));
        expect(dialog.getByLabelText('Exit size')).toHaveValue('');
        expect(dialog.getByRole('button', {name:'Save level'})).toBeDisabled();
        await userEvent.selectOptions(dialog.getByLabelText('Exit size unit'), 'base');
        await userEvent.type(dialog.getByLabelText('Exit size'), '1');
        await userEvent.click(dialog.getByRole('button', {name:'Save level'}));
        expect(api.setManualExit).toHaveBeenCalledWith(expect.anything(), 'SOL/USDT:USDT', {role:'tp', kind:'limit', price:110, size:0.25});
    });

    it('Full이 없으면 SL 일부 수량을 새 단계로 등록한다', async () => {
        api.getManual.mockResolvedValue(section({holdings:[{...holding, exits:[]}]}));
        renderAt();
        await userEvent.click(await screen.findByRole('button', {name:'Pick SL 94'}));
        const dialog = within(screen.getByRole('dialog', {name:'Edit TP / SL'}));
        await userEvent.click(dialog.getByRole('button', {name:'Partial'}));
        await userEvent.clear(dialog.getByLabelText('Exit size'));
        await userEvent.type(dialog.getByLabelText('Exit size'), '25');
        await userEvent.click(dialog.getByRole('button', {name:'Save level'}));
        expect(api.setManualExit).toHaveBeenCalledWith(expect.anything(), 'SOL/USDT:USDT', {role:'sl',kind:'market',price:94,size:0.25});
    });

    it('합계가 보유량을 넘는 단계는 API에 보내지 않는다', async () => {
        api.getManual.mockResolvedValue(section({holdings:[{...holding, exits:[{...holding.exits[0],quantity:3}]}]}));
        renderAt();
        await userEvent.click(await screen.findByRole('button', {name:'Pick SL 94'}));
        const dialog = within(screen.getByRole('dialog', {name:'Edit TP / SL'}));
        await userEvent.click(dialog.getByRole('button', {name:'Partial'}));
        await userEvent.clear(dialog.getByLabelText('Exit size'));
        await userEvent.type(dialog.getByLabelText('Exit size'), '50');
        await userEvent.click(dialog.getByRole('button', {name:'Save level'}));
        expect(await dialog.findByRole('alert')).toHaveTextContent('Sizes exceed');
        expect(api.setManualExit).not.toHaveBeenCalled();
    });

    it('등록 거절을 수량 창에 남기고 성공으로 표시하지 않는다', async () => {
        api.setManualExit.mockRejectedValueOnce(new Error('mock_refused'));
        renderAt();
        await userEvent.click(await screen.findByRole('button', {name:'Pick SL 94'}));
        const dialog=within(screen.getByRole('dialog', {name:'Edit TP / SL'}));
        await userEvent.click(dialog.getByRole('button', {name:'Save level'}));
        expect(await dialog.findByRole('alert')).toHaveTextContent('mock_refused');
        expect(screen.queryByText(/request accepted/)).not.toBeInTheDocument();
    });

    it('확인 중 보유 id가 바뀌면 창을 닫고 다음 보유분에 등록하지 않는다', async () => {
        renderAt();
        await userEvent.click(await screen.findByRole('button', {name:'Pick SL 94'}));
        api.getManual.mockResolvedValue(section({holdings:[{...holding,position_id:13}]}));
        document.dispatchEvent(new Event('visibilitychange'));
        await waitFor(()=>expect(screen.queryByRole('dialog', {name:'Edit TP / SL'})).not.toBeInTheDocument());
        expect(api.setManualExit).not.toHaveBeenCalled();
    });

    it('확인 중 마크 변경을 저장 직전에 다시 검사한다', async () => {
        renderAt();
        await userEvent.click(await screen.findByRole('button', {name:'Pick SL 94'}));
        api.getManualQuote.mockImplementation((_c: unknown, instrument: string)=>Promise.resolve(quote(instrument,{mark_price:90})));
        document.dispatchEvent(new Event('visibilitychange'));
        await waitFor(()=>expect(chart.props?.mark).toBe(90));
        const dialog=within(screen.getByRole('dialog', {name:'Edit TP / SL'}));
        await userEvent.click(dialog.getByRole('button', {name:'Save level'}));
        expect(await dialog.findByRole('alert')).toHaveTextContent('would fire');
        expect(api.setManualExit).not.toHaveBeenCalled();
    });

    it('신규 진입 전 차트 설정은 USDT 주문에만 첨부하고 주문 후에도 USDT로 초기화한다', async () => {
        api.getManual.mockResolvedValue(section({holdings:[],orders:[]}));
        renderAt('/manual/conn-1?sym=SOL%2FUSDT%3AUSDT');
        const input=within(await screen.findByLabelText('Manual order'));
        expect(input.getByLabelText('Size unit')).toHaveValue('usdt');
        await userEvent.type(input.getByLabelText('Limit price'),'100');
        await userEvent.type(input.getByRole('textbox',{name:'Size'}),'200');
        await userEvent.click(screen.getByRole('button',{name:'Pick SL 94'}));
        const dialog=within(screen.getByRole('dialog',{name:'Edit TP / SL'}));
        expect(dialog.getByText(/New entry/)).toBeInTheDocument();
        await userEvent.click(dialog.getByRole('button',{name:'Use for entry'}));
        expect(api.setManualExit).not.toHaveBeenCalled();
        expect(input.getByRole('region',{name:'SL risk preview'})).toHaveTextContent('12.00 USDT');
        await userEvent.click(input.getByRole('button',{name:'Buy / Long'}));
        await userEvent.click(input.getByRole('button',{name:'Place order'}));
        expect(api.sendManualOrder).toHaveBeenCalledWith(expect.anything(),'SOL/USDT:USDT',expect.objectContaining({amount:2,exits:[{role:'sl',kind:'market',price:94}]}));
        await waitFor(()=>expect(input.getByRole('textbox',{name:'Size'})).toHaveValue(''));
        expect(input.getByLabelText('Size unit')).toHaveValue('usdt');
    });

    it('보유 SL 수정은 신규 주문 설정과 수량·리스크를 덮어쓰지 않는다', async () => {
        renderAt();
        const input=within(await screen.findByLabelText('Manual order'));
        await userEvent.type(input.getByLabelText('Limit price'),'100');
        await userEvent.type(input.getByRole('textbox',{name:'Size'}),'200');
        await userEvent.click(input.getByRole('checkbox',{name:'TP / SL'}));
        await userEvent.type(input.getByLabelText('sl price 1'),'96');
        await userEvent.click(screen.getByRole('button',{name:'Pick SL 94'}));
        await userEvent.click(within(screen.getByRole('dialog',{name:'Edit TP / SL'})).getByRole('button',{name:'Save level'}));
        await waitFor(()=>expect(api.setManualExit).toHaveBeenCalledOnce());
        expect(input.getByLabelText('sl price 1')).toHaveValue('96');
        expect(input.getByRole('region',{name:'SL risk preview'})).toHaveTextContent('8.00 USDT');
    });

    it('종목 전환은 USDT 기본 단위로 돌아가며 미지정 TP/SL은 자동 첨부하지 않는다', async () => {
        renderAt();
        const input=within(await screen.findByLabelText('Manual order'));
        await userEvent.selectOptions(input.getByLabelText('Size unit'), 'base');
        await userEvent.click(screen.getByRole('button',{name:'ETH/USDT:USDT'}));
        expect(input.getByLabelText('Size unit')).toHaveValue('usdt');
        await userEvent.type(input.getByLabelText('Limit price'),'100');
        await userEvent.type(input.getByRole('textbox',{name:'Size'}),'200');
        await userEvent.click(input.getByRole('checkbox',{name:'TP / SL'}));
        await userEvent.click(input.getByRole('button',{name:'Buy / Long'}));
        await userEvent.click(input.getByRole('button',{name:'Place order'}));
        expect(api.sendManualOrder).toHaveBeenCalledWith(expect.anything(),'ETH/USDT:USDT', {
            action:'manual_entry',side:'long',amount:2,order_type:'limit',price:100,
        });
    });

    it('기존 TP 수정에는 신규 TP 진입가 방향 제한을 적용하지 않는다', async () => {
        api.getManual.mockResolvedValue(section({holdings:[{...holding,mark_price:90,exits:[{...holding.exits[0],exit_id:'tp-1',role:'tp',kind:'limit',price:110}]}]}));
        api.getManualQuote.mockImplementation((_c:unknown,instrument:string)=>Promise.resolve(quote(instrument,{mark_price:90})));
        renderAt();await userEvent.click(await screen.findByRole('button',{name:'Edit TP 95'}));
        await userEvent.click(within(screen.getByRole('dialog',{name:'Edit TP / SL'})).getByRole('button',{name:'Save level'}));
        await waitFor(()=>expect(api.setManualExit).toHaveBeenCalledWith(expect.anything(),'SOL/USDT:USDT',expect.objectContaining({exit_id:'tp-1',role:'tp',price:95})));
    });

    it('처음과 종목 전환 후 도구는 none이며 선택된 도구를 다시 누르면 해제한다', async () => {
        renderAt();await screen.findByLabelText('Manual order');expect(chart.props?.clickMode).toBeNull();
        const group=within(screen.getByRole('group',{name:'Chart click sets'}));
        await userEvent.click(group.getByRole('button',{name:'Limit'}));expect(chart.props?.clickMode).toBe('limit');
        await userEvent.click(group.getByRole('button',{name:'Limit'}));expect(chart.props?.clickMode).toBeNull();
        await userEvent.click(group.getByRole('button',{name:'SL'}));
        await userEvent.click(screen.getByRole('button',{name:'ETH/USDT:USDT'}));expect(chart.props?.clickMode).toBeNull();
    });

    it('도구 선택 뒤 선 편집을 열고 취소해도 도구는 none으로 돌아간다', async () => {
        renderAt();await screen.findByLabelText('Manual order');
        await userEvent.click(within(screen.getByRole('group',{name:'Chart click sets'})).getByRole('button',{name:'Limit'}));
        await userEvent.click(screen.getByRole('button',{name:'Pick SL 94'}));expect(chart.props?.clickMode).toBeNull();
        await userEvent.click(within(screen.getByRole('dialog',{name:'Edit TP / SL'})).getByRole('button',{name:'Cancel'}));expect(chart.props?.clickMode).toBeNull();
    });

    it('NEW ENTRY에서 시작한 차트 SL 선택은 보유분이 있어도 주문 입력에만 반영한다', async () => {
        renderAt();const input=within(await screen.findByLabelText('Manual order'));
        await userEvent.type(input.getByLabelText('Limit price'),'100');await userEvent.type(input.getByRole('textbox',{name:'Size'}),'1000');
        await userEvent.click(input.getByRole('checkbox',{name:'TP / SL'}));
        await userEvent.click(input.getByRole('button',{name:'Pick SL 1 on chart'}));expect(chart.props?.clickMode).toBe('sl');
        await userEvent.click(screen.getByRole('button',{name:'Pick SL 94'}));
        const dialog=within(screen.getByRole('dialog',{name:'Edit TP / SL'}));expect(dialog.getByLabelText('Exit price')).toHaveValue('94');
        expect(dialog.getByLabelText('Exit estimated PnL')).toHaveTextContent('-60.00 USDT');
        await userEvent.click(dialog.getByRole('button',{name:'Use for entry'}));
        expect(input.getByLabelText('sl price 1')).toHaveValue('94');expect(input.getByRole('region',{name:'SL risk preview'})).toHaveTextContent('60.00 USDT');expect(api.setManualExit).not.toHaveBeenCalled();expect(chart.props?.clickMode).toBeNull();
    });

    it('the held exit modal previews Full remainder and updates PnL for price and partial size', async () => {
        api.getManual.mockResolvedValue(section({holdings:[{...holding,exits:[{...holding.exits[0],covers:3},{...holding.exits[0],exit_id:'sl-fixed',price:98,quantity:1,covers:1}]}]}));
        renderAt();await userEvent.click(await screen.findByRole('button',{name:'Pick SL 94'}));
        const dialog=within(screen.getByRole('dialog',{name:'Edit TP / SL'}));
        expect(dialog.getByLabelText('Exit estimated PnL')).toHaveTextContent('-18.00 USDT');
        expect(dialog.getByLabelText('Exit estimated PnL')).toHaveTextContent('3 SOL');
        await userEvent.clear(dialog.getByLabelText('Exit price'));await userEvent.type(dialog.getByLabelText('Exit price'),'96');
        expect(dialog.getByLabelText('Exit estimated PnL')).toHaveTextContent('-12.00 USDT');
        await userEvent.click(dialog.getByRole('button',{name:'Partial'}));await userEvent.clear(dialog.getByLabelText('Exit size'));await userEvent.type(dialog.getByLabelText('Exit size'),'25');
        expect(dialog.getByLabelText('Exit estimated PnL')).toHaveTextContent('-4.00 USDT');
        expect(api.setManualExit).not.toHaveBeenCalled();
    });

    it('종목 전환 시 차트에 해당 보유분의 평균 진입가와 최초 진입 시각만 전달한다', async () => {
        const btc={...holding,position_id:13,instrument_id:'BTC/USDT:USDT',average_price:250,opened_at:'2026-10-15T02:30:00Z'};
        api.getManual.mockResolvedValue(section({holdings:[holding,btc]}));renderAt();
        await userEvent.click(await screen.findByRole('button',{name:/L BTC\/USDT/}));
        expect(chart.props?.holding).toEqual(btc);
        await userEvent.click(screen.getByRole('button',{name:'ETH/USDT:USDT'}));expect(chart.props?.holding).toBeNull();
    });

    it('차트에서 대기 주문을 옮기면 취소 후 같은 단계로 다시 내고 새 주문 id를 돌려준다', async () => {
        renderAt();
        await waitFor(() => expect(chart.props?.orders).toHaveLength(1));
        const onOrder = chart.props!.onOrder as (order: ManualOrder, change: { price?: number }) => Promise<OrderMove>;
        await expect(onOrder(restingOrder, { price: 92 })).resolves.toEqual({ ok: true, id: 'oh1_b' });

        expect(api.cancelManualOrder).toHaveBeenCalledWith(expect.anything(), 'oh1_a');
        expect(api.sendManualOrder).toHaveBeenCalledWith(expect.anything(), 'SOL/USDT:USDT', {
            action: 'manual_entry', side: 'long', amount: 2, order_type: 'limit', price: 92,
            exits: [{ role: 'sl', kind: 'market', price: 85 }],
        });
        expect(api.cancelManualOrder.mock.invocationCallOrder[0]).toBeLessThan(api.sendManualOrder.mock.invocationCallOrder[0]);
    });

    it('moves only the observed unfilled entry remainder and preserves every attached exit', async () => {
        const partial={...restingOrder,amount:6,filled:2,exits:[...restingOrder.exits,{role:'tp' as const,kind:'limit' as const,price:110,fraction:.25}]};
        api.getManual.mockResolvedValue(section({orders:[partial]}));renderAt();
        await screen.findByLabelText('Manual order');
        const move=chart.props!.onOrder as (order:ManualOrder,change:OrderChange)=>Promise<OrderMove>;
        await act(async()=>{ await expect(move(partial,{price:92})).resolves.toMatchObject({ok:true}); });
        expect(api.sendManualOrder).toHaveBeenCalledWith(expect.anything(),partial.instrument_id,expect.objectContaining({amount:4,price:92,exits:[{role:'sl',kind:'market',price:85},{role:'tp',kind:'limit',price:110,size:.25}]}));
    });

    it('uses the observed pending replacement for a partially-filled limit Undo', async () => {
        const partial={...restingOrder,client_order_id:'old-6',amount:6,filled:2,status:'partially_filled'};
        const replacement={...partial,client_order_id:'oh1_b',price:92,amount:4,filled:0,status:'pending'};
        api.getManual.mockResolvedValueOnce(section({orders:[partial]})).mockResolvedValue(section({orders:[replacement]}));
        renderAt();await screen.findByLabelText('Manual order');
        const move=chart.props!.onOrder as (order:ManualOrder,change:OrderChange)=>Promise<OrderMove>;
        await act(async()=>{ await expect(move(partial,{price:92})).resolves.toMatchObject({ok:true,id:'oh1_b',order:replacement}); });
    });

    it('does not provide Undo when the observed replacement has already filled', async () => {
        const partial={...restingOrder,client_order_id:'old-6',amount:6,filled:2,status:'partially_filled'};
        const replacement={...partial,client_order_id:'oh1_b',price:92,amount:4,filled:1,status:'partially_filled'};
        api.getManual.mockResolvedValueOnce(section({orders:[partial]})).mockResolvedValue(section({orders:[replacement]}));
        renderAt();await screen.findByLabelText('Manual order');
        const move=chart.props!.onOrder as (order:ManualOrder,change:OrderChange)=>Promise<OrderMove>;
        await act(async()=>{ await expect(move(partial,{price:92})).resolves.toEqual({ok:true,id:'oh1_b'}); });
    });

    it('can Undo a fully observed unfilled partial replacement through cancel and resend', async () => {
        const partial={...restingOrder,client_order_id:'old-6',amount:6,filled:2,status:'partially_filled'};
        const replacement={...partial,client_order_id:'new-4',price:92,amount:4,filled:0,status:'pending'};
        const restored={...replacement,client_order_id:'restored-4',price:90};
        api.getManual.mockResolvedValueOnce(section({orders:[partial]})).mockResolvedValueOnce(section({orders:[]})).mockResolvedValueOnce(section({orders:[replacement]})).mockResolvedValueOnce(section({orders:[]})).mockResolvedValue(section({orders:[restored]}));
        api.sendManualOrder.mockResolvedValueOnce({result:{outcomes:[{client_order_id:'new-4'}]}}).mockResolvedValueOnce({result:{outcomes:[{client_order_id:'restored-4'}]}});
        renderAt();await screen.findByLabelText('Manual order');
        const move=chart.props!.onOrder as (order:ManualOrder,change:OrderChange)=>Promise<OrderMove>;
        let moved: OrderMove | undefined;
        await act(async()=>{ moved=await move(partial,{price:92}); });
        expect(moved).toMatchObject({ok:true,id:'new-4',order:replacement});
        const observed = moved;
        if (!observed?.ok || !observed.order) throw new Error('expected an unfilled observed replacement');
        const undoTarget = observed.order;
        await act(async()=>{ await expect(move(undoTarget,{price:90})).resolves.toMatchObject({ok:true,id:'restored-4',order:restored}); });
        expect(api.cancelManualOrder).toHaveBeenNthCalledWith(1,expect.anything(),'old-6');
        expect(api.cancelManualOrder).toHaveBeenNthCalledWith(2,expect.anything(),'new-4');
        expect(api.sendManualOrder).toHaveBeenNthCalledWith(2,expect.anything(),replacement.instrument_id,expect.objectContaining({amount:4,price:90}));
    });

    it('still rejects Undo when the observed replacement has filled again', async () => {
        const replacement={...restingOrder,client_order_id:'oh1_b',price:92,amount:4,filled:0,status:'pending'};
        const filledAgain={...replacement,filled:1,status:'partially_filled'};
        api.getManual.mockResolvedValue(section({orders:[filledAgain]}));
        renderAt();await screen.findByLabelText('Manual order');
        const move=chart.props!.onOrder as (order:ManualOrder,change:OrderChange)=>Promise<OrderMove>;
        await expect(move(replacement,{price:90})).resolves.toEqual({ok:false,cancelled:false,reason:'The order changed. Choose it again.'});
        expect(api.cancelManualOrder).not.toHaveBeenCalled();
    });

    it('a move captured before a symbol switch cannot cancel or edit the new symbol', async () => {
        renderAt();await screen.findByLabelText('Manual order');
        const move=chart.props!.onOrder as (order:ManualOrder,change:OrderChange)=>Promise<OrderMove>;
        const exit=chart.props!.onExit as (level:ManualExitLevel,change:{price:number})=>Promise<boolean>;
        await userEvent.click(screen.getByRole('button',{name:'ETH/USDT:USDT'}));
        await expect(move(restingOrder,{price:92})).resolves.toMatchObject({ok:false,cancelled:false});
        await expect(exit(holding.exits[0],{price:97})).resolves.toBe(false);
        expect(api.cancelManualOrder).not.toHaveBeenCalled();expect(api.setManualExit).not.toHaveBeenCalled();
    });

    it('붙은 단계가 새 가격의 반대쪽이 되는 이동은 거는 주문을 건드리지 않고 거절한다', async () => {
        renderAt();
        await waitFor(() => expect(chart.props?.orders).toHaveLength(1));
        const onOrder = chart.props!.onOrder as (order: ManualOrder, change: { price?: number }) => Promise<OrderMove>;
        // 매수 지정가에 SL 85가 붙어 있다. 84로 끌면 SL이 진입가 위가 된다.
        const moved = await onOrder(restingOrder, { price: 84 });

        expect(moved).toMatchObject({ ok: false, cancelled: false });
        expect(api.cancelManualOrder).not.toHaveBeenCalled();
        expect(api.sendManualOrder).not.toHaveBeenCalled();
    });

    it('취소가 거절되면 새 주문을 내지 않고 그대로 걸려 있다고 말한다', async () => {
        renderAt();
        await waitFor(() => expect(chart.props?.orders).toHaveLength(1));
        api.cancelManualOrder.mockRejectedValueOnce(new Error('order_not_found'));
        const onOrder = chart.props!.onOrder as (order: ManualOrder, change: { price?: number }) => Promise<OrderMove>;

        await expect(onOrder(restingOrder, { price: 92 })).resolves.toMatchObject({ ok: false, cancelled: false });
        expect(api.sendManualOrder).not.toHaveBeenCalled();
    });

    it('취소 뒤 재주문이 거절되면 취소됐다고 말하고 원래 주문을 다시 낼 수 있다', async () => {
        renderAt();
        await waitFor(() => expect(chart.props?.orders).toHaveLength(1));
        api.sendManualOrder.mockRejectedValueOnce(new Error('entry_blocked'));
        const onOrder = chart.props!.onOrder as (order: ManualOrder, change: { price?: number }) => Promise<OrderMove>;
        const moved = await onOrder(restingOrder, { price: 92 });

        expect(moved).toMatchObject({ ok: false, cancelled: true, reason: expect.stringContaining('entry_blocked') });
        expect(api.cancelManualOrder).toHaveBeenCalledOnce();
        if (moved.ok || !moved.cancelled) throw new Error('unreachable');
        await expect(moved.restore()).resolves.toEqual({ ok: true, id: 'oh1_b' });
        expect(api.sendManualOrder).toHaveBeenLastCalledWith(expect.anything(), 'SOL/USDT:USDT', expect.objectContaining({ price: 90, amount: 2 }));
    });

    it('표에서 연 청산 창은 거절 사유를 창 안에 보이고 닫히지 않는다', async () => {
        api.getManual.mockResolvedValue(section({ holdings: [holding, { ...holding, position_id: 13, instrument_id: 'BTC/USDT:USDT' }] }));
        api.sendManualOrder.mockRejectedValue(new Error('close_waiting_for_cancellation'));
        renderAt();
        await waitFor(() => expect(screen.getByTestId('chart')).toHaveTextContent('SOL/USDT:USDT'));
        const rows = await screen.findAllByRole('button', { name: 'Close' });
        await userEvent.click(rows[1]);
        const dialog = screen.getByRole('dialog', { name: /BTC\/USDT:USDT · Close at market/ });
        await userEvent.click(within(dialog).getByRole('button', { name: 'Close at market' }));

        expect(await within(dialog).findByRole('alert')).toHaveTextContent('close_waiting_for_cancellation');
        expect(api.sendManualOrder).toHaveBeenCalledWith(expect.anything(), 'BTC/USDT:USDT', { action: 'close_position' });
    });

    it('차트에서 SL을 옮기면 그 단계 id로 가격만 바꾸고 Full은 Full로 둔다', async () => {
        api.setManualExit.mockResolvedValue({});
        renderAt();
        await waitFor(() => expect(chart.props?.holding).toBeTruthy());
        const onExit = chart.props!.onExit as (level: ManualHolding['exits'][number], change: { price?: number }) => Promise<boolean>;
        await expect(onExit(holding.exits[0], { price: 97 })).resolves.toBe(true);
        expect(api.setManualExit).toHaveBeenCalledWith(expect.anything(), 'SOL/USDT:USDT', { exit_id: 'sl-1', role: 'sl', kind: 'market', price: 97 });
    });

    it('설명 안 되는 차이는 확인을 받은 뒤에만 수동 보유로 기록한다', async () => {
        api.getManual.mockResolvedValue(section({
            residuals: [{ instrument_id: 'XRP/USDT:USDT', venue: -30, strategies: 0, manual: 0, residual: -30, entries_held: true } as ManualSection['residuals'][number]],
        }));
        renderAt();
        await userEvent.click(await screen.findByRole('tab', { name: /Needs Review/ }));
        await userEvent.click(screen.getByRole('button', { name: /It was mine/ }));
        expect(api.adoptResidual).not.toHaveBeenCalled();
        const dialog = screen.getByRole('dialog', { name: 'Confirm' });
        expect(dialog).toHaveTextContent('Record XRP/USDT:USDT SHORT 30 as your manual position? No order is sent.');
        await userEvent.click(within(dialog).getByRole('button', { name: 'Record' }));
        expect(api.adoptResidual).toHaveBeenCalledWith(expect.anything(), 'XRP/USDT:USDT', -30);
    });

    it('전략을 위해 손으로 산 차이는 그 종목의 전략을 찾아 확인 뒤 전략 보유로 기록한다', async () => {
        api.getManual.mockResolvedValue(section({
            residuals: [{ instrument_id: 'XRP/USDT:USDT', venue: 30, strategies: 0, manual: 0, residual: 30, entries_held: true } as ManualSection['residuals'][number]],
        }));
        api.searchManualInstruments.mockResolvedValue([
            { instrument_id: 'XRP/USDT:USDT', strategy_id: 'lt', strategy_leverage: 1, held: false, watched: false },
        ]);
        renderAt();
        await userEvent.click(await screen.findByRole('tab', { name: /Needs Review/ }));
        await userEvent.click(screen.getByRole('button', { name: /Entered for the strategy/ }));
        const dialog = await screen.findByRole('dialog', { name: 'Confirm' });
        expect(dialog).toHaveTextContent("Record XRP/USDT:USDT LONG 30 as strategy lt's position? No order is sent; the strategy plans from it.");
        expect(api.adoptResidual).not.toHaveBeenCalled();
        await userEvent.click(within(dialog).getByRole('button', { name: 'Record' }));
        expect(api.adoptResidual).toHaveBeenCalledWith(expect.anything(), 'XRP/USDT:USDT', 30, 'lt');
    });

    it('그 종목을 거래하는 전략이 없으면 전략 보유로 기록하지 않고 알린다', async () => {
        api.getManual.mockResolvedValue(section({
            residuals: [{ instrument_id: 'XRP/USDT:USDT', venue: 30, strategies: 0, manual: 0, residual: 30, entries_held: false } as ManualSection['residuals'][number]],
        }));
        api.searchManualInstruments.mockResolvedValue([
            { instrument_id: 'XRP/USDT:USDT', strategy_id: null, strategy_leverage: null, held: false, watched: false },
        ]);
        renderAt();
        await userEvent.click(await screen.findByRole('tab', { name: /Needs Review/ }));
        await userEvent.click(screen.getByRole('button', { name: /Entered for the strategy/ }));
        expect(await screen.findByRole('status', { name: '' })).toHaveTextContent('No strategy of this run trades XRP/USDT:USDT');
        expect(screen.queryByRole('dialog', { name: 'Confirm' })).not.toBeInTheDocument();
        expect(api.adoptResidual).not.toHaveBeenCalled();
    });

    it('사이드바에서 낸 주문 취소가 거절되면 그 사유를 보인다', async () => {
        api.cancelManualOrder.mockRejectedValue(new Error('order_not_found'));
        renderAt();
        await userEvent.click(await screen.findByRole('button', { name: 'Cancel order' }));
        expect(api.cancelManualOrder).not.toHaveBeenCalled();
        await userEvent.click(within(screen.getByRole('dialog', {name: 'Confirm'})).getByRole('button', {name: 'Confirm cancellation'}));
        expect(await screen.findByRole('alert')).toHaveTextContent('order_not_found');
    });

    it('바로 열면 봇 목록을 한 번 읽어 상단 연결 상태와 검토 표시를 채운다', async () => {
        renderAt();
        await waitFor(() => expect(bots.state.fetchBots).toHaveBeenCalledOnce());
    });

    it('봇이 계좌를 아직 못 읽었으면 그 이유를 보인다', async () => {
        api.getManual.mockRejectedValue(new Error('account not observed'));
        renderAt();
        expect(await screen.findByText('Manual trading is unavailable until the bot reports its account: account not observed')).toHaveAttribute('role', 'status');
    });
});
