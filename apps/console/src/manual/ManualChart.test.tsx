import { act, fireEvent, render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';
import { ManualChart } from './ManualChart';
import { newLevel } from './model';

// Keep the chart's real click routing; only its external canvas API is stubbed.
const canvas = vi.hoisted(() => ({ click: null as null | ((event: { point: { y: number } }) => void), priceLine: vi.fn(), markers: vi.fn(), range:null as {from:number;to:number}|null, setRange:vi.fn(), fit:vi.fn() }));
vi.mock('lightweight-charts', () => ({
    LineSeries: {}, HistogramSeries: {}, CandlestickSeries: {}, ColorType: { Solid: 'solid' }, CrosshairMode: { Normal: 0 },
    createSeriesMarkers: () => ({ setMarkers: canvas.markers, detach: vi.fn() }),
    createChart: () => {let removed=false; return ({
        timeScale: () => ({getVisibleLogicalRange:()=>canvas.range,setVisibleLogicalRange:canvas.setRange,fitContent:canvas.fit,subscribeVisibleLogicalRangeChange:vi.fn(),unsubscribeVisibleLogicalRangeChange:vi.fn()}),
        paneSize:()=>({height:400,width:800}),
        subscribeClick: (handler: typeof canvas.click) => { canvas.click = handler; },
        addSeries: () => ({
            coordinateToPrice: (y: number) => y, priceToCoordinate: (price: number) => price,
            setData: vi.fn(), createPriceLine: (options: unknown) => { canvas.priceLine(options); return { applyOptions: vi.fn() }; }, removePriceLine: vi.fn(),
        }),
        panes:()=>[{setStretchFactor:vi.fn()}],
        removeSeries:()=>{if(removed)throw new Error('Value is undefined');},
        priceScale: () => ({ applyOptions: vi.fn() }), remove:()=>{removed=true;},
        applyOptions: vi.fn(),
    });},
}));

const props = (): ComponentProps<typeof ManualChart> => ({
    instrument: 'SOL/USDT:USDT', candles: [], candleSeconds: 3600, precision: 2, mark: 100, orders: [], clickMode: 'sl',
    holding: {
        position_id: 12, instrument_id: 'SOL/USDT:USDT', side: 'long', amount: 4, average_price: 100,
        leverage: 3, mark_price: 100, unrealized_pnl: 0, fees: 0, funding_fee: 0, source: 'dashboard',
        opened_at: '', updated_at: '', strategies: 0, plain_exits: false,
        risk: { amount: null, coverage: 0, pct_capital: null, pct_equity: null }, exits: [],
    },
    ticket: { side: null, orderType: 'limit', price: '100', size: '2', unit: 'base', leverage: 1, tpsl: true, levels: [{ ...newLevel('sl'), price: '96' }] },
    onTicket: vi.fn(), onClickMode: vi.fn(), onLevel: vi.fn(), onExit: vi.fn(), onOrder: vi.fn(),
});

describe('ManualChart level editor', () => {
    it('평균 진입가 선 라벨은 캔들 범위 밖의 최초 진입 날짜와 현지 시각도 표시한다', () => {
        const state = props();
        state.holding!.opened_at = '2026-10-14T00:00:00Z';
        const opened = new Date(state.holding!.opened_at);
        const view = render(<ManualChart {...state} />);
        expect(canvas.priceLine).toHaveBeenCalledWith(expect.objectContaining({
            price: 100,
            title: `Avg entry 100.00 · L 4 SOL · ${opened.toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' })} (local)`,
        }));
        expect(view.getByLabelText('Chart position entry').querySelector('time')).toHaveAttribute('datetime', opened.toISOString());
        view.rerender(<ManualChart {...state} holding={{...state.holding!, average_price: 105}} />);
        expect(canvas.priceLine).toHaveBeenCalledWith(expect.objectContaining({price:105,title:`Avg entry 105.00 · L 4 SOL · ${opened.toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' })} (local)`}));
        view.rerender(<ManualChart {...state} holding={{...state.holding!, opened_at: ''}} />);
        expect(view.getByLabelText('Chart position entry').querySelector('time')).toHaveTextContent('—');
        view.rerender(<ManualChart {...state} holding={null} />);
        expect(view.queryByLabelText('Chart position entry')).not.toBeInTheDocument();
    });
    it.each(['long', 'short'] as const)('보유 %s의 최초 진입 시점이 캔들 구간 안이면 해당 봉에 방향 마커를 표시한다', side => {
        const state = props();
        const start = Date.parse('2026-10-21T00:00:00Z') / 1000;
        state.candles = [0,1,2].map(i => ({time:start+i*3600,open:99,high:101,low:98,close:100,volume:1}));
        state.holding = {...state.holding!,side,opened_at:'2026-10-21T01:25:00Z'};
        const view = render(<ManualChart {...state} />);
        expect(canvas.markers).toHaveBeenLastCalledWith([expect.objectContaining({time:start+3600,shape:side==='long'?'arrowUp':'arrowDown',text:side==='long'?'BUY':'SELL'})]);
        view.rerender(<ManualChart {...state} holding={{...state.holding!,opened_at:'2026-10-20T23:59:00Z'}} />);
        expect(canvas.markers).toHaveBeenLastCalledWith([]);
        view.rerender(<ManualChart {...state} holding={{...state.holding!,opened_at:'2026-10-21T03:00:00Z'}} />);
        expect(canvas.markers).toHaveBeenLastCalledWith([]);
        view.rerender(<ManualChart {...state} holding={null} />);
        expect(canvas.markers).toHaveBeenLastCalledWith([]);
    });
    it('도구를 고르지 않은 차트 클릭은 입력이나 수량 창을 만들지 않는다', () => {
        const state=props();render(<ManualChart {...state} clickMode={null} />);
        act(()=>canvas.click!({point:{y:94}}));
        expect(state.onLevel).not.toHaveBeenCalled();expect(state.onTicket).not.toHaveBeenCalled();
    });
    it.each(['sl','tp'] as const)('%s 가격 클릭은 수량 편집 요청만 만들고 바로 주문이나 입력 변경을 하지 않는다', role => {
        const state=props();
        const view=render(<ManualChart {...state} />);
        view.rerender(<ManualChart {...state} clickMode={role} />);
        act(()=>canvas.click!({point:{y:94}}));
        expect(state.onLevel).toHaveBeenCalledExactlyOnceWith(role,94);
        expect(state.onTicket).not.toHaveBeenCalled();
        expect(state.onExit).not.toHaveBeenCalled();
        expect(state.onClickMode).toHaveBeenCalledWith(null);
    });

    it('보유 여부와 관계없이 신규 진입 chip 클릭은 주문 패널 설정을 편집한다', () => {
        const state=props();
        const view=render(<ManualChart {...state} />);
        fireEvent.click(view.getByRole('slider',{name:'SL Full (new entry) at 96.00'}));
        expect(state.onLevel).toHaveBeenCalledWith('sl',96,{index:0});
        expect(state.onExit).not.toHaveBeenCalled();
    });

    it('신규 진입 chip을 수평 드래그하면 주문 패널 비율만 갱신한다', () => {
        const state=props();
        const view=render(<ManualChart {...state} />);
        const chip=view.getByRole('slider',{name:'SL Full (new entry) at 96.00'});
        fireEvent.pointerDown(chip,{clientX:200,clientY:96});
        fireEvent.pointerMove(window,{clientX:50,clientY:96});
        fireEvent.pointerUp(window);
        expect(state.onTicket).toHaveBeenCalledWith({...state.ticket,levels:[{...state.ticket.levels[0],full:false,pct:'50'}]});
        expect(state.onExit).not.toHaveBeenCalled();
    });

    it('미제출 가격선은 도구 미선택 상태에서 드래그하고 Esc 취소할 수 있다', () => {
        const state=props();const view=render(<ManualChart {...state} clickMode={null} />);
        const line=view.getByRole('slider',{name:'Entry limit at 100.00'});
        fireEvent.pointerDown(line,{clientX:200,clientY:100});fireEvent.pointerMove(window,{clientX:200,clientY:94});fireEvent.keyDown(window,{key:'Escape'});fireEvent.pointerUp(window);
        fireEvent.click(line);expect(state.onLevel).not.toHaveBeenCalled();
        expect(state.onTicket).not.toHaveBeenCalled();expect(state.onClickMode).toHaveBeenCalledWith(null);
        fireEvent.pointerDown(line,{clientX:200,clientY:100});fireEvent.pointerMove(window,{clientX:200,clientY:90});fireEvent.pointerUp(window);
        expect(state.onTicket).toHaveBeenCalledWith({...state.ticket,price:'90'});expect(state.onOrder).not.toHaveBeenCalled();
    });

    it('기존 TP는 진입가를 지나도 즉시 발동하지 않으면 가격을 수정할 수 있다', async () => {
        const state=props();state.mark=90;state.holding!.exits=[{exit_id:'tp-1',role:'tp',kind:'limit',price:110,quantity:null,client_order_id:null,refused:null,created_at:null,updated_at:null,covers:4,order_status:'NEW',reduce_only:true,locks_profit:false}];
        const view=render(<ManualChart {...state} />);const line=view.getByRole('slider',{name:'TP Full at 110.00'});
        await act(async()=>{fireEvent.pointerDown(line,{clientX:200,clientY:110});fireEvent.pointerMove(window,{clientX:200,clientY:95});fireEvent.pointerUp(window);});
        expect(state.onExit).toHaveBeenCalledWith(state.holding!.exits[0],{price:95});
    });
});

it('unmounting an indicator chart never removes a series from a destroyed canvas',()=>{
    const setting={instance_id:'rsi',id:'rsi',params:{length:14},visible:true,hiddenColumns:[]};
    const calculation={spec_hash:'x',calculation_origin:1,input_end:1,status:'ready',series:[{instance_id:'rsi',column:'rsi',pane:'separate' as const,style:'line' as const,points:[{time:1,value:50}],status:'ready'}]};
    const view=render(<ManualChart {...props()} calculation={calculation} settings={[setting]} />);
    expect(()=>view.unmount()).not.toThrow();
});

it('prepending candles preserves the visible timestamp position without refitting',()=>{
    const candle=(time:number)=>({time,open:1,high:2,low:0,close:1,volume:1});
    canvas.range={from:0,to:2};canvas.fit.mockClear();canvas.setRange.mockClear();
    const state=props();
    const view=render(<ManualChart {...state} candles={[candle(3),candle(4),candle(5)]}/>);
    expect(canvas.fit).toHaveBeenCalledTimes(1);
    view.rerender(<ManualChart {...state} candles={[1,2,3,4,5].map(candle)}/>);
    expect(canvas.setRange).toHaveBeenLastCalledWith({from:2,to:4});
    expect(canvas.fit).toHaveBeenCalledTimes(1);
    canvas.range=null;
});
