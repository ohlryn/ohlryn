import { originLabel, originSummary } from './provenance';
import { useExitPlacement, type PlacementTarget } from './useExitPlacement';
import { addChartLayers } from './chartLayers';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { CandlestickSeries, ColorType, CrosshairMode, createChart, createSeriesMarkers } from 'lightweight-charts';
import type { AutoscaleInfo, IChartApi, IPriceLine, ISeriesApi, ISeriesMarkersPluginApi, Time, UTCTimestamp } from 'lightweight-charts';
import type { ChartCalculation, ChartSetting, Candle, ManualFill, ManualExitLevel, ManualHolding, ManualOrder } from '../types';
import { managedExits, visibleExits, base, draftPnl, exitEstimates, exitPnl, fmt, pnlLabel, qty, wouldFireNow, type ExitEstimate, type Side, type TicketState } from './model';
import { PnlEstimate } from './PnlEstimate';
import { candleEnd, fillEffect, mapManualFills } from './tradeHistory';
import { useToast } from './feedback';

export type LevelSource = { exitId: string } | { index: number } | { entry: true } | { position: true };

export interface OrderChange { price?: number; amount?: number }

export type ClickMode = 'limit' | 'tp' | 'sl' | null;

/**
 * What came of moving a resting order: replaced (under a new id, when the bot
 * said which), left as it was, or -- the case that must not pass for the
 * second -- cancelled with its replacement refused, so nothing rests now.
 */
export type OrderMove =
    | { ok: true; id: string | null }
    | { ok: false; cancelled: false; reason: string }
    | { ok: false; cancelled: true; reason: string; restore: () => Promise<OrderMove> };

type LineMeta =
    | { kind: 'exit'; level: ManualExitLevel }
    | { kind: 'venue-exit'; level: ManualExitLevel }
    | { kind: 'order'; order: ManualOrder }
    | { kind: 'pending-exit'; order: ManualOrder; index: number }
    | { kind: 'draft-price' }
    | { kind: 'draft-level'; index: number }
    | { kind: 'position' }
    | { kind: 'placement' }
    | { kind: 'static' };

interface Drag {
    line: Line; key: string; stamp: string; direct: boolean; pointerId: number;
    axis: 'x' | 'y' | null; x0: number; y0: number; price0: number; pct0: number; price: number; pct: number;
}
const lineKey = (line: Line) => {
    const meta = line.meta;
    return (meta.kind === 'exit' || meta.kind === 'venue-exit') ? `exit:${meta.level.exit_id}` : meta.kind === 'order' ? `order:${meta.order.client_order_id}`
        : meta.kind === 'pending-exit' ? `pending:${meta.order.client_order_id}:${meta.index}` : meta.kind === 'draft-level' ? `entry:${meta.index}` : meta.kind;
};

interface Line { price: number; color: string; title: string; dashed: boolean; meta: LineMeta }

interface Props {
    instrument: string;
    timeframe?: string;
    onLoadMore?: () => Promise<void>;
    onWindow?: (start:number,end:number) => void;
    calculation?: ChartCalculation|null;
    settings?: ChartSetting[];
    candles: Candle[];
    fills?: ManualFill[] | null;
    candleSeconds: number;
    precision: number;
    mark: number | null;
    currency?: string;
    entryLast?: number | null;
    cashAccount?: boolean;
    holding: ManualHolding | null;
    orders: ManualOrder[];
    ticket: TicketState;
    onTicket: (next: TicketState) => void;
    clickMode: ClickMode;
    onClickMode: (mode: ClickMode) => void;
    /** Propose a stop for the current holding; the parent confirms before sending. */
    onLevel: (role: 'tp' | 'sl', price: number, source?: LevelSource) => void;
    /** Move or resize one closing level at once; resolves to whether the bot took it. */
    onExit: (level: ManualExitLevel, change: { price?: number; fraction?: number | null }) => Promise<boolean>;
    /** Re-place a resting order at a new price or size; resolves to the replacement's client id. */
    onOrder: (order: ManualOrder, change: OrderChange) => Promise<OrderMove>;
    onCancelExit?: (level: ManualExitLevel) => void;
    onClosePosition?: () => void;
}

const SIZE_STEP = 1;

/** The instrument's candles, with every price the operator has an order or a draft at. */
export const ManualChart = ({ instrument, timeframe, onLoadMore, onWindow, calculation=null, settings=[], candles, fills=null, candleSeconds, precision, mark, currency='USDT', entryLast=null, cashAccount=false, holding, orders, ticket, onTicket, clickMode, onClickMode, onLevel, onExit, onOrder, onCancelExit, onClosePosition }: Props) => {
    const container = useRef<HTMLDivElement>(null);
    const chips = useRef<HTMLDivElement>(null);
    const chartRef = useRef<IChartApi | null>(null);
    const seriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
    const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
    const priceLines = useRef<IPriceLine[]>([]);
    const dragging = useRef<Drag | null>(null);
    const [dragView, setDragView] = useState<Drag | null>(null);
    const moving = useRef(false);
    const justDragged = useRef(false);
    const [message, setMessage] = useState<{ text: string; bad: boolean } | null>(null);
    const [, redraw] = useState(0);
    const toast = useToast();
    const history = useRef({onLoadMore,onWindow,candles});
    useEffect(() => {history.current={onLoadMore,onWindow,candles};});
    const previousFirst = useRef<number|null>(null);
    const changingData = useRef(false);
    const latest = useRef({ ticket, onTicket, clickMode, onClickMode, onLevel });
    useEffect(() => { latest.current = { ticket, onTicket, clickMode, onClickMode, onLevel }; });

    const fillGroups = useMemo(() => mapManualFills(fills ?? [],candles,candleSeconds,timeframe,instrument),[fills,candles,candleSeconds,timeframe,instrument]);
    const fillGroupsRef = useRef(fillGroups);
    useEffect(() => {fillGroupsRef.current=fillGroups;},[fillGroups]);
    const [selectedFill,setSelectedFill] = useState<string|null>(null);
    const fillDetail = fills == null ? undefined : fillGroups.find(group=>group.id===selectedFill);

    const side: Side | null = holding ? holding.side : null;
    const opened = new Date(holding?.opened_at || NaN);
    const openedValid = Number.isFinite(opened.getTime());
    const openedLocal = openedValid ? opened.toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' }) : '—';
    const entryLabel = holding ? `Avg entry ${fmt(holding.average_price, precision)} · ${holding.side === 'long' ? 'L' : 'S'} ${qty(holding.amount)} ${instrument.split('/')[0]} · ${openedLocal} (local)` : '';
    const placement = useExitPlacement({
        instrument, precision, chart:chartRef, series:seriesRef, container,
        binding:target => JSON.stringify(target === 'position' ? [instrument,precision,holding?.position_id,holding?.side,holding?.amount,holding?.average_price] : [instrument,precision,ticket]),
        propose:(role,price,target) => onLevel(role,price,target === 'entry' ? {entry:true} : {position:true}),
        clearClickMode:() => onClickMode(null),
    });
    const initialLevelPrice = (role: 'tp' | 'sl', target: PlacementTarget) => {
        const anchor = target === 'position' ? mark ?? holding?.average_price : ticket.orderType === 'limit' && Number(ticket.price)>0 ? Number(ticket.price) : entryLast;
        const direction = (target === 'position' ? holding?.side : ticket.side) === 'short' ? -1 : 1;
        return Number(((anchor ?? 0) * (1 + direction * (role === 'tp' ? 0.01 : -0.01))).toFixed(precision));
    };
    const placementButton = (role: 'tp' | 'sl', target: PlacementTarget) => <button key={role} type="button"
        aria-label={`Add ${target} ${role.toUpperCase()}`}
        onPointerDown={event => { if (!dragging.current && !moving.current) placement.start(role,target,initialLevelPrice(role,target),event); }}
        onClick={event => {event.stopPropagation();placement.click(role,target,initialLevelPrice(role,target));}}
        style={{touchAction:'none'}} title="Click to choose price and size, or drag up/down to set the price"
        className={`px-2 py-1 font-semibold hover:bg-white/10 ${role === 'tp' ? 'text-green-400' : 'text-red-400'}`}>{role.toUpperCase()}</button>;
    const lines: Line[] = [];
    if (holding) {
        lines.push({ price: holding.average_price, color: '#a78bfa', title: entryLabel, dashed: false, meta: { kind: 'position' } });
        for (const role of ['tp', 'sl'] as const) {
            const levels = visibleExits(holding.exits).filter(level => level.role === role);
            levels.forEach((level, n) => lines.push({
                price: level.price,
                color: role === 'tp' ? '#22c55e' : '#ef4444',
                title: `${role.toUpperCase()}${levels.length > 1 ? n + 1 : ''} ${level.source === 'venue' ? 'Venue account' : level.quantity == null ? 'Full' : `${Math.round((level.quantity / holding.amount) * 100)}%`}${role === 'tp' && level.kind === 'market' ? ' mkt' : ''}`,
                dashed: true,
                meta: { kind: level.source === 'venue' ? 'venue-exit' : 'exit', level },
            }));
        }
    }
    for (const order of orders) {
        if (order.price != null) lines.push({ price: order.price, color: '#3b82f6', title: `Limit ${order.side.toUpperCase()} ${qty(order.amount - order.filled)}`, dashed: false, meta: { kind: 'order', order } });
        for (const [index, level] of order.exits.entries()) {
            lines.push({ price: level.price, color: level.role === 'tp' ? '#22c55e' : '#ef4444', title: `${level.role.toUpperCase()} ${level.fraction == null ? 'Full' : `${Math.round(level.fraction * 100)}%`} (pending)`, dashed: true, meta: { kind: 'pending-exit', order, index } });
        }
    }
    if (ticket.orderType === 'limit' && Number(ticket.price) > 0) {
        lines.push({ price: Number(ticket.price), color: '#facc15', title: 'Entry limit', dashed: true, meta: { kind: 'draft-price' } });
    }
    if (ticket.tpsl) {
        ticket.levels.forEach((level, index) => {
            if (Number(level.price) > 0) {
                lines.push({ price: Number(level.price), color: level.role === 'tp' ? '#22c55e' : '#ef4444', title: `${level.role.toUpperCase()} ${level.full ? 'Full' : `${level.pct}%`} (new entry)`, dashed: true, meta: { kind: 'draft-level', index } });
            }
        });
    }
    if (placement.preview?.moved) lines.push({price:placement.preview.price,color:placement.preview.role==='tp'?'#22c55e':'#ef4444',title:`New ${placement.preview.role.toUpperCase()} · choose size on drop`,dashed:true,meta:{kind:'placement'}});
    const stamp = (line: Line) => {
        const meta = line.meta;
        const target = meta.kind === 'exit'
            ? [holding?.position_id, holding?.side, holding?.amount, holding?.average_price, meta.level.exit_id, meta.level.role, meta.level.kind, meta.level.price, meta.level.quantity, meta.level.covers, meta.level.client_order_id]
            : meta.kind === 'order' || meta.kind === 'pending-exit'
                ? [meta.order.client_order_id,meta.order.side,meta.order.status,meta.order.price,meta.order.amount,meta.order.filled,meta.order.exits]
                : ticket;
        return JSON.stringify([instrument,timeframe,precision,target]);
    };
    const estimateLine = (line: Line, drag: Drag | null): ExitEstimate | null => {
        const meta = line.meta;
        const selected = drag?.key === lineKey(line) ? drag : null;
        const price = selected?.price ?? line.price;
        const target = drag?.line.meta;
        if (meta.kind === 'exit' && holding) {
            if (target?.kind === 'exit' && drag?.axis === 'x') {
                const levels = managedExits(holding.exits).map(level => ({
                    role:level.role, price:level.price,
                    quantity:level.exit_id===target.level.exit_id ? drag.pct>=100 ? null : drag.pct/100*holding.amount : level.quantity,
                }));
                return exitEstimates(holding.side,holding.average_price,holding.amount,levels)[managedExits(holding.exits).findIndex(level=>level.exit_id===meta.level.exit_id)];
            }
            const quantity = Number.isFinite(meta.level.covers) && meta.level.covers >= 0 ? meta.level.covers : null;
            return {quantity,pnl:exitPnl(holding.side,holding.average_price,price,quantity)};
        }
        if (meta.kind === 'pending-exit') {
            const movingEntry = target?.kind === 'order' && target.order.client_order_id===meta.order.client_order_id;
            const total = (meta.order.amount-meta.order.filled) * (movingEntry && drag?.axis==='x' ? drag.pct/100 : 1);
            const entry = movingEntry ? drag!.price : meta.order.price;
            const levels = meta.order.exits.map((level,index)=>({role:level.role,price:index===meta.index?price:level.price,quantity:level.fraction==null?null:level.fraction*total}));
            return exitEstimates(meta.order.side==='buy'?'long':'short',entry ?? NaN,total,levels)[meta.index];
        }
        if (meta.kind === 'draft-level') {
            let preview = target?.kind === 'draft-price' ? {...ticket,price:String(drag!.price)} : ticket;
            if (target?.kind === 'draft-level' && drag) {
                preview = {...preview,levels:ticket.levels.map((level,index)=>index===target.index ? {
                    ...level,price:String(drag.price),...(drag.axis==='x'?{full:drag.pct>=100,pct:String(drag.pct)}:{}),
                }:level)};
            }
            return draftPnl(preview,entryLast,cashAccount).estimates[meta.index];
        }
        return null;
    };
    const displayLines = lines.map(line => {
        const selected = dragView?.key===lineKey(line) ? dragView : null;
        const title = selected?.axis==='x' && (line.meta.kind==='exit'||line.meta.kind==='draft-level')
            ? line.title.replace(/Full|[\d.]+%/,selected.pct>=100?'Full':`${qty(selected.pct)}%`) : line.title;
        return {...line,title,price:selected?.price??line.price,estimate:estimateLine(line,dragView)};
    });
    const linesRef = useRef(lines);
    useEffect(() => { linesRef.current = lines; });

    const say = useCallback((text: string, bad = false) => {
        setMessage({ text, bad });
        window.setTimeout(() => setMessage(current => (current?.text === text ? null : current)), 2200);
    }, []);

    // The chart itself: made once per instrument.
    useEffect(() => {
        const element = container.current;
        if (!element) return;
        const chart = createChart(element, {
            autoSize: true,
            layout: { background: { type: ColorType.Solid, color: '#0f1117' }, textColor: '#6b7280', fontSize: 11 },
            grid: { vertLines: { color: '#1c2030' }, horzLines: { color: '#1c2030' } },
            rightPriceScale: { borderColor: '#2a2f42' },
            timeScale: { borderColor: '#2a2f42', timeVisible: true },
            crosshair: { mode: CrosshairMode.Normal },
        });
        const series = chart.addSeries(CandlestickSeries, {
            upColor: '#22c55e', downColor: '#ef4444', borderVisible: false, wickUpColor: '#22c55e', wickDownColor: '#ef4444',
            priceFormat: { type: 'price', precision, minMove: Math.pow(10, -precision) },
            // A take profit or stop beyond the candles shown is still on screen, with
            // its chip to drag: the scale stretches to the levels drawn.
            autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
                const shown = original();
                const prices = linesRef.current.filter(line=>line.meta.kind!=='placement').map(line => line.price).filter(Number.isFinite);
                if (!shown?.priceRange || !prices.length) return shown;
                return {
                    ...shown,
                    priceRange: {
                        minValue: Math.min(shown.priceRange.minValue, ...prices),
                        maxValue: Math.max(shown.priceRange.maxValue, ...prices),
                    },
                };
            },
        });
        chartRef.current = chart;
        seriesRef.current = series;
        markersRef.current = createSeriesMarkers(series);
        chart.subscribeClick(param => {
            if (justDragged.current) { justDragged.current = false; return; }
            const flag = fillGroupsRef.current.find(group=>group.id===param.hoveredObjectId);
            if (flag) {setSelectedFill(flag.id);return;}
            if (!param.point || (param.paneIndex ?? 0) !== 0) return;
            const price = series.coordinateToPrice(param.point.y);
            if (price == null) return;
            const value = Number(price).toFixed(precision);
            const { ticket: current, onTicket: change, clickMode: mode, onClickMode: setMode } = latest.current;
            if (!mode) return;
            if (mode === 'limit') {
                change({ ...current, side: null, orderType: 'limit', price: value });
                setMode(null);
                return;
            }
            latest.current.onLevel(mode, Number(value));
            // One price selection per click; size is chosen in the editor.
            setMode(null);
        });
        let rangeTimer: ReturnType<typeof setTimeout> | undefined;
        const onRange = () => {
            if (changingData.current) return;
            clearTimeout(rangeTimer);
            rangeTimer=setTimeout(()=>{
                const range=chart.timeScale().getVisibleLogicalRange();
                const {candles:rows,onLoadMore:load,onWindow:window}=history.current;
                if (!range || !rows.length) return;
                const from=Math.max(0,Math.floor(range.from)-100);
                const to=Math.min(rows.length-1,Math.ceil(range.to)+100,from+4999);
                if (rows[from]&&rows[to]) window?.(rows[from].time,rows[to].time);
                if (range.from < 30) void load?.();
            },150);
        };
        chart.timeScale().subscribeVisibleLogicalRangeChange(onRange);
        return () => {
            clearTimeout(rangeTimer);
            chart.timeScale().unsubscribeVisibleLogicalRangeChange(onRange);
            previousFirst.current=null;
            markersRef.current?.detach();
            markersRef.current = null;
            chart.remove();
            chartRef.current = null;
            seriesRef.current = null;
            priceLines.current = [];
        };
    }, [instrument, precision]);

    useEffect(() => {
        const series = seriesRef.current;
        if (!series) return;
        const chart=chartRef.current!;
        const range=chart.timeScale().getVisibleLogicalRange();
        const added=previousFirst.current==null?0:candles.findIndex(candle=>candle.time===previousFirst.current);
        changingData.current=true;
        series.setData(candles.map(candle => ({ time: candle.time as UTCTimestamp, open: candle.open, high: candle.high, low: candle.low, close: candle.close })));
        if (added>0&&range) chart.timeScale().setVisibleLogicalRange({from:Number(range.from)+added,to:Number(range.to)+added});
        if (previousFirst.current==null&&candles.length) chart.timeScale().fitContent();
        previousFirst.current=candles[0]?.time ?? null;
        changingData.current=false;
    }, [instrument, precision, candles]);

    useEffect(() => {
        const chart=chartRef.current;
        if (!chart) return;
        changingData.current=true;
        const cleanup=addChartLayers(chart,calculation,settings);
        changingData.current=false;
        return () => { if (chartRef.current === chart) cleanup(); };
    },[instrument,precision,calculation,settings]);

    const openedSeconds = opened.getTime() / 1000;
    useEffect(() => {
        // Attach to the containing candle only; never snap an out-of-range
        // entry to the first/last visible candle or invent a fill price.
        const candle = candles.find(item => {
            const next=candleEnd(item.time,candleSeconds,timeframe);
            return openedSeconds>=item.time&&openedSeconds<next;
        });
        markersRef.current?.setMarkers(fills != null ? fillGroups.map(group=>group.marker) : holding && candle ? [{
            time: candle.time as UTCTimestamp,
            position: holding.side === 'long' ? 'belowBar' : 'aboveBar',
            shape: holding.side === 'long' ? 'arrowUp' : 'arrowDown',
            color: holding.side === 'long' ? '#22c55e' : '#ef4444',
            text: holding.side === 'long' ? 'BUY' : 'SELL',
        }] : []);
    }, [instrument, precision, candles, candleSeconds, timeframe, openedSeconds, holding, fills, fillGroups]);

    // Price lines: redrawn whenever what they show changes.
    const signature = lines.map(line => `${lineKey(line)}:${line.meta.kind==='placement'?'preview':line.price}:${line.title}`).join('|');
    useEffect(() => {
        const series = seriesRef.current;
        if (!series) return;
        for (const line of priceLines.current) series.removePriceLine(line);
        priceLines.current = linesRef.current.map(line => series.createPriceLine({
            price: line.price, color: line.color, lineWidth: line.meta.kind === 'static' ? 1 : 2, lineStyle: line.dashed ? 2 : 0, axisLabelVisible: true, title: line.title,
        }));
        // Lines alone do not rescale the chart; ask it to, so a new level comes into view.
        chartRef.current?.priceScale('right').applyOptions({ autoScale: true });
    }, [instrument, precision, signature]);
    useEffect(() => {
        displayLines.forEach((line,index) => priceLines.current[index]?.applyOptions({price:line.price,title:line.title}));
    });

    // Chips follow their lines as the chart scrolls and scales.
    useEffect(() => {
        let frame = 0;
        const follow = () => {
            const series = seriesRef.current;
            const box = chips.current;
            if (series && box) {
                box.style.height=`${chartRef.current!.paneSize(0).height}px`;
                const height = chartRef.current!.paneSize(0).height;
                const placements: {element:HTMLElement;y:number;half:number}[] = [];
                box.querySelectorAll<HTMLElement>('[data-chip], [data-line]').forEach(element => {
                    const line = linesRef.current[Number(element.dataset.chip ?? element.dataset.line)];
                    const drag = dragging.current;
                    const y = line ? series.priceToCoordinate(drag?.key===lineKey(line)?drag.price:line.price) : null;
                    if (element.dataset.line != null) element.style.width=`${chartRef.current!.paneSize(0).width}px`;
                    if (y == null) { element.style.display = 'none'; return; }
                    element.style.display = '';
                    if (element.dataset.chip == null) {element.style.top=`${y}px`;return;}
                    placements.push({element,y,half:Math.max(element.offsetHeight,24)/2});
                });
                // Nearby price lines keep their exact prices; stack their controls
                // so a pending level cannot cover Close or another order's ×.
                placements.sort((a,b)=>a.y-b.y);
                let bottom=0;
                for(const item of placements){item.y=Math.max(item.half,item.y,bottom+item.half+3);bottom=item.y+item.half;}
                let top=height;
                for(const item of placements.reverse()){item.y=Math.min(item.y,top-item.half-3);top=item.y-item.half;item.element.style.top=`${Math.max(item.half,item.y)}px`;}

            }
            frame = requestAnimationFrame(follow);
        };
        frame = requestAnimationFrame(follow);
        return () => cancelAnimationFrame(frame);
    }, []);

    const sizeOf = (line: Line): number | null => {
        if (line.meta.kind === 'exit' && holding) return line.meta.level.quantity == null ? 100 : Math.round((line.meta.level.quantity / holding.amount) * 100);
        if (line.meta.kind === 'draft-level') { const level = ticket.levels[line.meta.index]; return level.full ? 100 : Number(level.pct) || 0; }
        return null;
    };

    const [stranded, setStranded] = useState<{ text: string; restore: () => void } | null>(null);
    const tell = useCallback(function tell(label: string, moved: OrderMove, undo: (() => Promise<OrderMove>) | null) {
        if (moved.ok) {
            toast.show(`${label} — replaced on the venue`, undo ? [{ label: 'Undo', run: () => { void undo().then(back => tell('Undone', back, null)); } }] : []);
        } else if (!moved.cancelled) {
            toast.show(`${label} — not changed: ${moved.reason}`, [], 'bad');
        } else {
            // Apart from the toast, which the next drag replaces: the order it
            // showed is gone from the venue, and that stays said until dismissed.
            setStranded({
                text: `${label}: the old order was cancelled but the new one was refused (${moved.reason}). Nothing rests now.`,
                restore: () => { setStranded(null); void moved.restore().then(back => tell('Original order', back, null)); },
            });
        }
    }, [toast]);

    const finish = useCallback(async (line: Line, axis: 'x' | 'y' | null, price: number, price0: number, pct: number, pct0: number) => {
        const meta = line.meta;
        const { ticket: current, onTicket: change } = latest.current;
        if (axis === 'y' && price !== price0) {
            if (!Number.isFinite(price) || price <= 0) { say('Choose a positive price', true); redraw(n => n + 1); return; }
            if (meta.kind === 'draft-price') { change({ ...current, side: null, price: String(price) }); return; }
            if (meta.kind === 'draft-level') { change({ ...current, side: null, levels: current.levels.map((level, i) => (i === meta.index ? { ...level, price: String(price) } : level)) }); return; }
            if (meta.kind === 'exit' && side) {
                if (wouldFireNow(side, meta.level.role, mark, price)) { say(`${meta.level.role === 'tp' ? 'Take profit' : 'Stop loss'} must stay ${(side === 'long') === (meta.level.role === 'tp') ? 'above' : 'below'} the mark ${fmt(mark, precision)} — not moved`, true); redraw(n => n + 1); return; }
                const before = meta.level.price;
                const label = `${meta.level.role.toUpperCase()} ${fmt(before, precision)} → ${fmt(price, precision)}`;
                if (await onExit(meta.level, { price })) {
                    toast.show(`${label} — sent to the venue`, [{ label: 'Undo', run: () => { void onExit(meta.level, { price: before }).then(ok => toast.show(ok ? 'Restored' : 'Could not restore', [], ok ? 'info' : 'bad', 2500)); } }]);
                } else toast.show(`${label} — refused`, [], 'bad');
                return;
            }
            if (meta.kind === 'order') {
                const before = meta.order.price ?? price0;
                const label = `${meta.order.instrument_id} order price ${fmt(before, precision)} → ${fmt(price, precision)}`;
                const moved = await onOrder(meta.order, { price });
                // What was placed: the order's remainder, nothing of it filled yet.
                const placed = { ...meta.order, client_order_id: moved.ok ? moved.id ?? '' : '', price, amount: meta.order.amount - meta.order.filled, filled: 0 };
                tell(label, moved, moved.ok && moved.id ? () => onOrder(placed, { price: before }) : null);
            }
            return;
        }
        if (axis === 'x' && pct !== pct0) {
            const full = pct >= 100;
            if (meta.kind === 'draft-level') { change({ ...current, side: null, levels: current.levels.map((level, i) => (i === meta.index ? { ...level, full, pct: String(full ? 100 : pct) } : level)) }); return; }
            if (meta.kind === 'exit' && holding) {
                const others = managedExits(holding.exits).filter(level => level.role === meta.level.role && level.exit_id !== meta.level.exit_id && level.quantity != null).reduce((sum, level) => sum + (level.quantity ?? 0), 0);
                let fraction: number | null = full ? null : pct / 100;
                if (fraction != null && others + fraction * holding.amount > holding.amount + 1e-12) {
                    fraction = Math.max(0, (holding.amount - others) / holding.amount);
                    say(`Capped at ${Math.round(fraction * 100)}% — the other ${meta.level.role.toUpperCase()} levels hold the rest`, true);
                }
                if (fraction === 0) { redraw(n => n + 1); return; }
                const before = meta.level.quantity == null ? null : meta.level.quantity / holding.amount;
                const label = `${meta.level.role.toUpperCase()} size ${before == null ? 'Full' : `${Math.round(before * 100)}%`} → ${fraction == null ? 'Full' : `${Math.round(fraction * 100)}%`}`;
                if (await onExit(meta.level, { fraction })) {
                    toast.show(`${label} — sent to the venue`, [{ label: 'Undo', run: () => { void onExit(meta.level, { fraction: before }); } }]);
                } else toast.show(`${label} — refused`, [], 'bad');
                return;
            }
            if (meta.kind === 'order') {
                const amount0 = meta.order.amount - meta.order.filled;
                const amount = Number((amount0 * pct / 100).toPrecision(8));
                const moved = await onOrder(meta.order, { amount });
                const placed = { ...meta.order, client_order_id: moved.ok ? moved.id ?? '' : '', amount, filled: 0 };
                tell(`${meta.order.instrument_id} order size ${qty(amount0)} → ${qty(amount)}`, moved, moved.ok && moved.id ? () => onOrder(placed, { amount: amount0 }) : null);
            }
        }
    }, [holding, mark, onExit, onOrder, precision, say, side, tell, toast]);

    const cancelDrag = useCallback((text = 'Drag cancelled') => {
        const active = dragging.current !== null;
        dragging.current = null;
        justDragged.current = true;
        setDragView(null);
        chartRef.current?.applyOptions({ handleScroll:true,handleScale:true });
        if (active) say(text);
    }, [say]);
    // Polling may reorder the lines, but a gesture never changes its captured target.
    useEffect(() => {
        const drag = dragging.current ?? dragView;
        if (drag) {
            const current = lines.find(line=>lineKey(line)===drag.key);
            if (!current || stamp(current)!==drag.stamp) cancelDrag('Target changed — not moved');
        }
    });
    useEffect(() => () => {
        dragging.current=null;
    }, [instrument,precision]);

    useEffect(() => {
        const down = () => { justDragged.current=false; };
        const move = (event: PointerEvent) => {
            const drag=dragging.current, series=seriesRef.current, element=container.current;
            if (!drag || !series || !element || event.pointerId!==drag.pointerId) return;
            const dx=event.clientX-drag.x0,dy=event.clientY-drag.y0;
            const meta=drag.line.meta;
            const sized=meta.kind==='exit'||meta.kind==='draft-level'||meta.kind==='order';
            if (!drag.axis && (drag.direct?Math.abs(dy)>4:Math.hypot(dx,dy)>4)) drag.axis=!drag.direct&&Math.abs(dx)>Math.abs(dy)&&sized?'x':'y';
            if (drag.axis==='y') {
                const price=series.coordinateToPrice(event.clientY-element.getBoundingClientRect().top);
                if (price==null) return;
                drag.price=Number(Number(price).toFixed(precision));
                const bad=meta.kind==='exit'&&side?wouldFireNow(side,meta.level.role,mark,drag.price):!Number.isFinite(drag.price)||drag.price<=0;
                const estimate=estimateLine(drag.line,drag);
                setMessage({text:`${drag.line.title.split(' ')[0]} ${fmt(drag.price,precision)}${estimate?` · ${pnlLabel(estimate.pnl,currency)}`:''}`,bad});
            } else if (drag.axis==='x') {
                drag.pct=Math.max(SIZE_STEP,Math.min(meta.kind==='order'?200:100,Math.round((drag.pct0+dx/3)/SIZE_STEP)*SIZE_STEP));
                if (meta.kind==='exit' && holding && drag.pct<100) {
                    const reserved=managedExits(holding.exits).filter(level=>level.role===meta.level.role && level.exit_id!==meta.level.exit_id).reduce((sum,level)=>sum+(level.quantity??0),0);
                    drag.pct=Math.min(drag.pct,Math.max(0,(holding.amount-reserved)/holding.amount*100));
                }
                setMessage({text:meta.kind==='order'?`Order size ${drag.pct}%`:`${drag.line.title.split(' ')[0]} ${drag.pct>=100?'Full':`${drag.pct}%`}`,bad:false});
            }
            setDragView({...drag});
        };
        const up = (event: PointerEvent) => {
            const drag=dragging.current;
            if (!drag || event.pointerId!==drag.pointerId) return;
            dragging.current=null;
            chartRef.current?.applyOptions({handleScroll:true,handleScale:true});
            justDragged.current=drag.axis!=null;
            setDragView(null);setMessage(null);
            const current=linesRef.current.find(line=>lineKey(line)===drag.key);
            if (!current || stamp(current)!==drag.stamp) {say('Target changed — not moved',true);return;}
            moving.current=true;
            void finish(drag.line,drag.axis,drag.price,drag.price0,drag.pct,drag.pct0).finally(()=>{moving.current=false;});
        };
        const cancel = () => cancelDrag();
        const key = (event: KeyboardEvent) => {if(event.key==='Escape'){latest.current.onClickMode(null);cancelDrag();}};
        window.addEventListener('pointerdown',down);
        window.addEventListener('pointermove',move);
        window.addEventListener('pointerup',up);
        window.addEventListener('pointercancel',cancel);
        window.addEventListener('blur',cancel);
        window.addEventListener('keydown',key);
        return () => {
            window.removeEventListener('pointerdown',down);window.removeEventListener('pointermove',move);window.removeEventListener('pointerup',up);
            window.removeEventListener('pointercancel',cancel);window.removeEventListener('blur',cancel);window.removeEventListener('keydown',key);
        };
    });

    const startDrag = (index: number, event: React.PointerEvent, direct=false) => {
        if (event.button!==0 || dragging.current) return;
        if (moving.current) {say('Waiting for the previous move');return;}
        justDragged.current=false;
        latest.current.onClickMode(null);
        const line=lines[index];
        event.preventDefault();event.stopPropagation();
        const pct=line.meta.kind==='order'?100:sizeOf(line)??100;
        dragging.current={line,key:lineKey(line),stamp:stamp(line),direct,pointerId:event.pointerId,axis:null,x0:event.clientX,y0:event.clientY,price0:line.price,pct0:pct,price:line.price,pct};
        chartRef.current?.applyOptions({handleScroll:false,handleScale:false});
    };

    return (
        <div className="relative w-full h-full">
            <div ref={container} className="absolute inset-0" data-testid="manual-chart" />
            <div role="group" aria-label="New entry TP / SL" className="absolute right-16 top-2 z-20 flex items-center rounded border border-yellow-500/30 bg-surface/95 text-[11px] shadow"><span className="px-2 text-gray-400">New entry</span>{placementButton('tp','entry')}{placementButton('sl','entry')}</div>
            {fillDetail && <section aria-label="Manual fill details" className="absolute right-3 top-8 z-30 max-h-[65%] w-72 max-w-[85%] overflow-y-auto rounded-lg border border-gray-700 bg-surface/95 p-3 shadow-xl text-xs">
                <div className="flex justify-between gap-2 mb-2"><strong>{instrument} · {fillDetail.fills.length} fill{fillDetail.fills.length===1?'':'s'}</strong><button type="button" aria-label="Close fill details" className="text-gray-400 hover:text-white" onClick={()=>setSelectedFill(null)}>×</button></div>
                <div className="space-y-3">{fillDetail.fills.map(fill=><div key={fill.id}>
                    <div className="font-semibold text-gray-200">{fillEffect(fill)} {fill.side.toUpperCase()} · #{fill.position_id}</div>
                    <div className="text-blue-300">{originLabel(fill.provenance?.origin)}</div>
                    <div className="text-gray-400">{new Date(fill.at).toLocaleString()} (local)</div>
                    <div className="text-gray-500">Fees {fill.fees == null ? 'unconfirmed' : fmt(fill.fees)}{fill.provenance?.execution_id ? ` · fill ${fill.provenance.execution_id}` : ''}</div>
                    <div className="font-mono">{fmt(fill.price,precision)} {currency} · {qty(fill.quantity)} {base(instrument)}</div>
                    {(fill.effect==='reduce'||fill.effect==='close')&&<div className="text-gray-300">Realized PnL {fill.realized_pnl==null?'—':`${fill.realized_pnl>0?'+':''}${fmt(fill.realized_pnl)}`} {currency}</div>}
                </div>)}</div>
                <p className="text-[10px] text-gray-500 mt-2">Recorded executions. Flags belong to the candle; details show actual fill prices. Realized PnL excludes fees and funding.</p>
            </section>}
            <div ref={chips} className="absolute inset-0 pointer-events-none z-10 overflow-hidden">
                {displayLines.map((line, index) => {
                    if (line.meta.kind === 'static') return null;
                    if (line.meta.kind === 'position' && holding) return <div key="position" data-chip={index} className="pointer-events-auto absolute left-2 z-20 -translate-y-1/2 flex items-center divide-x divide-green-500/30 rounded border border-green-500/60 bg-surface/95 text-[11px] font-mono shadow">
                        <span className="px-2 py-1 text-green-300">{holding.side.toUpperCase()} · {qty(holding.amount)} {base(instrument)}</span>
                        <span title={`Source: ${originSummary(holding.origins)}`} className={`px-2 py-1 ${(holding.unrealized_pnl ?? 0) >= 0 ? 'text-green-400' : 'text-red-400'}`}>PnL {holding.unrealized_pnl == null ? '—' : `${holding.unrealized_pnl>=0?'+':''}${fmt(holding.unrealized_pnl)}`}</span>
                        <span>{placementButton('tp','position')}{placementButton('sl','position')}</span>
                        {onClosePosition && <button type="button" aria-label="Close manual position" title="Close this manual position at market" onClick={event=>{event.stopPropagation();onClosePosition();}} className="px-2 py-1 text-gray-400 hover:text-red-400">×</button>}
                    </div>;
                    if (line.meta.kind === 'placement') return <div key="placement" data-chip={index} role="note" className="pointer-events-none absolute left-2 -translate-y-1/2 rounded border border-violet-400/50 bg-surface/95 px-2 py-1 text-xs text-white">{line.title} · {fmt(line.price,precision)}</div>;
                    const readOnly=line.meta.kind==='pending-exit' || line.meta.kind==='venue-exit';
                    const shownPct=dragView?.key===lineKey(line)&&dragView.axis==='x'?dragView.pct:null;
                    const size = line.meta.kind === 'order' ? qty(line.meta.order.amount - line.meta.order.filled) : (() => { const pct = shownPct ?? sizeOf(line); return pct == null ? null : pct >= 100 ? 'Full' : `${pct}%`; })();
                    const tone = line.meta.kind === 'order' ? 'border-blue-500/50 text-blue-300'
                        : line.meta.kind === 'draft-price' ? 'border-yellow-500/50 text-yellow-300'
                            : line.color === '#22c55e' ? 'border-green-500/50 text-green-300' : 'border-red-500/50 text-red-300';
                    const label = line.meta.kind === 'order' ? line.meta.order.side.toUpperCase() : line.meta.kind === 'draft-price' ? 'Limit' : line.title.split(' ')[0].replace(/\d+$/, '');
                    return (
                        <div key={lineKey(line)}>
                        {!readOnly && <div data-line={index} aria-label={`Move ${line.title} price line`} onPointerDown={event=>startDrag(index,event,true)}
                            title="Drag the price line up or down. Esc cancels."
                            className="pointer-events-auto absolute left-0 h-2 -translate-y-1/2 cursor-ns-resize hover:bg-white/10" style={{touchAction:'none'}} />}
                        <div
                            data-chip={index}
                            role={readOnly ? 'note' : 'slider'}
                            aria-label={`${line.title} at ${fmt(line.price, precision)}`}
                            aria-valuenow={line.price}
                            tabIndex={readOnly ? undefined : 0}
                            onPointerDown={readOnly ? undefined : event => startDrag(index, event)}
                            onClick={event => {
                                event.stopPropagation();
                                if (justDragged.current) return;
                                if (line.meta.kind === 'exit') onLevel(line.meta.level.role, line.price, { exitId: line.meta.level.exit_id });
                                if (line.meta.kind === 'draft-level') onLevel(ticket.levels[line.meta.index].role, line.price, { index: line.meta.index });
                            }}
                            onKeyDown={event => {
                                if (event.key !== 'Enter') return;
                                if (line.meta.kind === 'exit') onLevel(line.meta.level.role, line.price, { exitId: line.meta.level.exit_id });
                                if (line.meta.kind === 'draft-level') onLevel(ticket.levels[line.meta.index].role, line.price, { index: line.meta.index });
                            }}
                            style={{touchAction:'none'}}
                            className={`pointer-events-auto absolute left-2 z-10 -translate-y-1/2 flex items-center gap-1 select-none rounded-md border bg-surface/90 backdrop-blur px-1.5 py-0.5 text-[10.5px] font-mono shadow ${readOnly?'cursor-default':'cursor-grab'} ${tone}`}
                            title={line.meta.kind === 'venue-exit' ? 'Account order on the venue. Not counted as manual SL risk.' : readOnly ? 'Attached to the pending entry. Edit after it fills. Moving it now requires cancelling and re-entering; fills during cancellation can change the size.' : 'Drag up or down to move the price, left or right to change the size'}
                        >
                            <span className="opacity-60">⠿</span><span>{label}</span><span className="text-white">{fmt(line.price, precision)}</span>
                            {size && <span className="px-1 rounded bg-white/10 text-white">{size}</span>}
                            {(line.meta.kind === 'draft-price' || line.meta.kind === 'draft-level') && <span className="text-gray-400">New entry</span>}
                            {line.meta.kind==='venue-exit' && <span className="text-gray-400">Venue · account</span>}
                            {line.meta.kind==='pending-exit' && <span className="text-gray-400">Pending · read only</span>}
                            {(line.meta.kind === 'exit' || line.meta.kind === 'venue-exit') && onCancelExit && <button type="button" aria-label={`Cancel ${line.meta.kind==='venue-exit'?'venue ':''}${line.meta.level.role.toUpperCase()} ${fmt(line.price,precision)}`} title="Cancel this TP / SL order" onPointerDown={event=>event.stopPropagation()} onClick={event=>{event.stopPropagation();if(line.meta.kind==='exit'||line.meta.kind==='venue-exit') onCancelExit(line.meta.level);}} className="ml-1 border-l border-current/30 px-1.5 py-0.5 text-gray-400 hover:text-red-400">×</button>}
                            {line.estimate && <PnlEstimate estimate={line.estimate} currency={currency} asset={base(instrument)}/>}
                        </div>
                        </div>
                    );
                })}
            </div>
            {message && <div className={`absolute left-1/2 -translate-x-1/2 bottom-3 z-20 text-xs px-3 py-1.5 rounded-lg border ${message.bad ? 'bg-red-500/15 text-red-300 border-red-500/30' : 'bg-surface-elevated text-gray-200 border-border-subtle'}`}>{message.text}</div>}
            {toast.element}
            {stranded && (
                <div role="alert" className="absolute left-1/2 -translate-x-1/2 top-14 z-30 flex items-center gap-3 text-xs px-3 py-2 rounded-lg border bg-red-500/15 text-red-200 border-red-500/30 max-w-[90%]">
                    <span>{stranded.text}</span>
                    <button type="button" onClick={stranded.restore} className="px-2 py-0.5 rounded text-blue-300 hover:text-white whitespace-nowrap">Place the original again</button>
                    <button type="button" aria-label="Dismiss" onClick={() => setStranded(null)} className="text-red-300/70 hover:text-white">×</button>
                </div>
            )}
            <span className="sr-only">Click mode {clickMode ?? 'none'}</span>
            {holding && <span className="sr-only" aria-label="Chart position entry" title={`First entry · Browser local time (${Intl.DateTimeFormat().resolvedOptions().timeZone})`}>
                Avg entry {fmt(holding.average_price, precision)} · {qty(holding.amount)} {instrument.split('/')[0]} · Opened (local) <time dateTime={openedValid ? opened.toISOString() : undefined}>{openedLocal}</time>
            </span>}
        </div>
    );
};
