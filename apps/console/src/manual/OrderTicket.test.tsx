import { fireEvent, render, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ManualQuote } from '../types';
import { OrderTicket } from './OrderTicket';
import { newLevel, type TicketState } from './model';

const venue = vi.hoisted(() => ({ unit: 'USDT', cashAccount: false }));
vi.mock('../hooks/useVenue', () => ({ useVenue: () => venue }));
beforeEach(() => { venue.unit = 'USDT'; venue.cashAccount = false; });

const ticket = (overrides: Partial<TicketState> = {}): TicketState => ({
    side: null, orderType: 'limit', price: '100', size: '4', unit: 'base', leverage: 1, tpsl: true,
    levels: [{ ...newLevel('sl'), price: '95' }], ...overrides,
});

const show = (state = ticket(), wallet: number | null = 1000, equity: number | null = 1200) => {
    render(<OrderTicket instrument="SOL/USDT:USDT" ticket={state} onChange={vi.fn()} quote={null}
        available={800} wallet={wallet} equity={equity} marginPolicy="cross" blocks={[]}
        onPlace={vi.fn()} sending={false} failure={null} />);
    const risk = within(screen.getByRole('region', { name: 'SL risk preview' }));
    return { risk, value: (label: string) => risk.getByText(label).nextElementSibling };
};

describe('OrderTicket SL preview', () => {
    it('uses one-percent steps for entry size without placing an order', () => {
        const change=vi.fn();const place=vi.fn();
        render(<OrderTicket instrument="SOL/USDT:USDT" ticket={ticket()} onChange={change} quote={null}
            available={800} wallet={1000} equity={1200} marginPolicy="cross" blocks={[]}
            onPlace={place} sending={false} failure={null}/>);
        const slider=screen.getByRole('slider',{name:'Share of available margin'});
        expect(slider).toHaveAttribute('step','1');
        fireEvent.change(slider,{target:{value:'33'}});
        expect(change).toHaveBeenCalledWith(expect.objectContaining({unit:'base',size:'2.64'}));
        expect(place).not.toHaveBeenCalled();
    });

    it('shows each TP and SL estimate using the Full remainder while keeping the SL aggregate', () => {
        const {risk}=show(ticket({levels:[{...newLevel('tp',false,25),price:'110'},{...newLevel('tp'),price:'120'},{...newLevel('sl'),price:'95'}]}));
        expect(screen.getByLabelText('TP 1 estimated PnL')).toHaveTextContent('+10.00 USDT');
        expect(screen.getByLabelText('TP 2 estimated PnL')).toHaveTextContent('+60.00 USDT');
        expect(screen.getByLabelText('SL 1 estimated PnL')).toHaveTextContent('-20.00 USDT');
        expect(risk.getByText('Estimated loss at SL').nextElementSibling).toHaveTextContent('20.00 USDT');
    });
    it.each([
        ['long', '95', 'Assumes LONG entry'],
        ['short', '105', 'Assumes SHORT entry'],
    ])('%s는 주문 전 방향을 명시하고 부분 SL이 덮는 수량만 손실에 포함한다', (_side, price, assumption) => {
        const { risk, value } = show(ticket({ levels: [{ ...newLevel('sl', false, 25), price }] }));
        expect(risk.getByText(assumption)).toBeInTheDocument();
        expect(value('Estimated loss at SL')).toHaveTextContent('5.00 USDT');
        expect(value('Wallet balance risk')).toHaveTextContent('0.50%');
        expect(value('Equity risk')).toHaveTextContent('0.42%');
        expect(value('SL coverage')).toHaveTextContent('25% of entry size');
        expect(risk.getByText('Loss shown is for the covered size only. The rest has no SL.')).toBeInTheDocument();
    });

    it.each([
        [{ price: '' }, 'Enter a valid entry price to estimate SL loss.'],
        [{ orderType: 'market' }, 'Enter a valid entry price to estimate SL loss.'],
        [{ size: '' }, 'Enter a valid size to estimate SL loss.'],
        [{ levels: [] }, 'Add an SL price to estimate loss.'],
        [{ levels: [{ ...newLevel('sl'), price: '100' }] }, 'Check SL prices and sizes to estimate loss.'],
        [{ levels: [{ ...newLevel('sl', false, 0), price: '95' }] }, 'Check SL prices and sizes to estimate loss.'],
        [{ levels: [{ ...newLevel('sl', false, -10), price: '95' }] }, 'Check SL prices and sizes to estimate loss.'],
        [{ levels: [{ ...newLevel('sl', false, 110), price: '95' }] }, 'Check SL prices and sizes to estimate loss.'],
        [{ levels: [{ ...newLevel('sl'), price: 'Infinity' }] }, 'Check SL prices and sizes to estimate loss.'],
    ] satisfies [Partial<TicketState>, string][])('미완성 또는 잘못된 입력 %j은 0 리스크로 보이지 않는다', (overrides, message) => {
        const { risk, value } = show(ticket(overrides));
        expect(value('Estimated loss at SL')).toHaveTextContent('—');
        expect(value('Wallet balance risk')).toHaveTextContent('—');
        expect(risk.getByText(message)).toBeInTheDocument();
    });

    it.each([null, 0, -100, Number.NaN, Number.POSITIVE_INFINITY])('잔고 기준 %s는 비율을 계산할 수 없으며 손실금액은 유지한다', balance => {
        const { value } = show(ticket(), balance, balance);
        expect(value('Estimated loss at SL')).toHaveTextContent('20.00 USDT');
        expect(value('Wallet balance risk')).toHaveTextContent('—');
        expect(value('Equity risk')).toHaveTextContent('—');
    });

    it('비워 둔 첫 SL은 건너뛰고 주문에 포함될 SL로 미리보기 방향을 추정한다', () => {
        const { risk, value } = show(ticket({ levels: [newLevel('sl', false, 50), { ...newLevel('sl', false, 50), price: '95' }] }));
        expect(risk.getByText('Assumes LONG entry')).toBeInTheDocument();
        expect(value('Estimated loss at SL')).toHaveTextContent('10.00 USDT');
        expect(value('SL coverage')).toHaveTextContent('50% of entry size');
    });

    it('현금 계좌는 자체 통화와 LONG 기준을 유지한다', () => {
        venue.unit = 'KRW'; venue.cashAccount = true;
        const { value } = show();
        expect(value('Estimated loss at SL')).toHaveTextContent('20.00 KRW');
        expect(screen.getByLabelText('SL 1 estimated PnL')).toHaveTextContent('-20.00 KRW');
        expect(screen.queryByRole('button', { name: 'Sell / Short' })).not.toBeInTheDocument();
        expect(screen.getByRole('option', { name: 'KRW' })).toBeInTheDocument();
    });

    it('USDT 주문의 증거금 검사는 종목에 고정된 레버리지를 사용한다', () => {
        const quote: ManualQuote = { instrument_id:'SOL/USDT:USDT',tradable:true,refusal:null,price:100,mark_price:100,funding_rate:null,next_funding_at:null,price_precision:2,min_quantity:null,min_notional:null,leverage:3,leverage_fixed_by:'manual_holding',declared_by:[],strategy_positions:[],strategy_net:null };
        render(<OrderTicket instrument="SOL/USDT:USDT" ticket={ticket({unit:'usdt',size:'1000'})} onChange={vi.fn()} quote={quote} available={800} wallet={1000} equity={1200} marginPolicy="cross" blocks={[]} onPlace={vi.fn()} sending={false} failure={null} />);
        expect(screen.getByRole('button', { name:'Buy / Long' })).toBeEnabled();
        expect(screen.getByText('333.33')).toBeInTheDocument();
    });
});
