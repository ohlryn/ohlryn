import { searchManualInstruments, getManualHistory, getAccountOrderPage, getManualQuote, getManualRisk } from '../services/api';
import { ManualTradingStatus } from './ManualTradingStatus';
import { ManualTradingView } from './ManualTradingView';
import { useManualFills } from './useManualFills';
import { useManualChartData, useChartSettings, useChartCalculation } from './useManualChart';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useParams, useSearchParams } from 'react-router-dom';
import { useConnectionStore } from '../store/connectionStore';
import { useBotStore } from '../store/botStore';
import type { AccountOrderObservation, ManualExitLevel, ManualHolding, ManualOrder } from '../types';
import { type CancelReview } from './CancelOrderDialog';
import { getErrorMessage } from '../utils/errors';
import {
    adoptResidual,
    cancelManualOrder,
    cancelVenueExit,
    cancelAccountOrder,
    releaseManual,
    removeManualExit,sendManualOrder,
    setManualExit,
    watchInstrument,
    type ExitLevelInput
} from '../services/api';
import type { OperatorReceipt } from '../services/operatorCommands';
import { useCommands, useManualData } from './useManual';
import { useConfirm, useToast } from './feedback';
import { type ClickMode, type OrderMove, type OrderChange, type LevelSource } from './ManualChart';
import { type ManualTab } from './ManualTabs';
import { type LevelEdit } from './ExitLevelDialog';
import { useVenue } from '../hooks/useVenue';
import { managedExits, draftPnl, exitEstimates, figures, fmt, levelSteps, levelsForOrder, newLevel, onItsSide, qty, wouldFireNow, type EditedLevel, type Side, type TicketState } from './model';


const blankTicket = (tpsl: boolean): TicketState => ({
    side: null, orderType: 'limit', price: '', size: '', unit: 'usdt', leverage: 1, tpsl,
    levels: tpsl ? [{ ...newLevel('tp', false, 0), pct: '' }, newLevel('sl')] : [],
});

/** The connection's own trading screen: the operator's positions, beside and apart from every strategy. */
export const ManualTrading = () => {
    const { connectionId } = useParams<{ connectionId: string }>();
    const [params] = useSearchParams();
    // A different connection, or a link to one symbol, starts the screen afresh.
    return <ManualScreen key={`${connectionId}:${params.get('sym') ?? ''}`} connectionId={connectionId} symbol={params.get('sym')} />;
};

const ManualScreen = ({ connectionId, symbol }: { connectionId: string | undefined; symbol: string | null }) => {
    // A cash account pays no funding and counts its minimums in its own currency.
    const venue = useVenue(connectionId);
    const connection = useConnectionStore(state => state.connections.find(c => c.id === connectionId));
    const [chosen, setChosen] = useState<string | null>(symbol);
    const [timeframe, setTimeframe] = useState('1h');
    const [ticket, setTicket] = useState<TicketState>(blankTicket(false));
    const [clickMode, setClickMode] = useState<ClickMode>(null);
    const [entryPick, setEntryPick] = useState<{ role: 'tp' | 'sl'; index: number } | null>(null);
    const [levelEdit, setLevelEdit] = useState<LevelEdit | null>(null);
    const [tab, setTab] = useState<ManualTab>('positions');
    const confirm = useConfirm();
    const [cancelReview, setCancelReview] = useState<CancelReview | null>(null);
    const toast = useToast();
    // Opened directly, nothing has read the bots yet: the navbar's status and
    // review mark come from that read.
    const botsKnown = useBotStore(state => state.bots.length > 0);
    const fetchBots = useBotStore(state => state.fetchBots);
    useEffect(() => {
        if (botsKnown) return;
        const timer = setTimeout(() => { void fetchBots(); }, 0);
        return () => clearTimeout(timer);
    }, [botsKnown, fetchBots]);
    const [now, setNow] = useState(() => Date.now());
    useEffect(() => {
        const timer = setInterval(() => setNow(Date.now()), 1_000);
        return () => clearInterval(timer);
    }, []);

    // Resolved against what the bot reports, so a fresh screen opens on something real.
    const [fallback, setFallback] = useState('');
    const instrument = chosen ?? fallback;
    const data = useManualData(connection, instrument);
    const { section, quote, blocks } = data;
    const chartData = useManualChartData(connection, instrument, timeframe);
    const {candles} = chartData;
    const {settings,save:saveSettings} = useChartSettings(connection?.id ?? '', instrument);
    const [visibleWindow,setVisibleWindow] = useState<{key:string;start:number;end:number}|null>(null);
    const chartKey = `${connection?.id}:${instrument}:${timeframe}`;
    const visible = visibleWindow?.key === chartKey ? visibleWindow : undefined;
    const candleSeconds = timeframe==='1M'?0:Number.parseInt(timeframe)*({m:60,h:3600,d:86400,w:604800}[timeframe.at(-1)!] ?? 3600);
    const fills = useManualFills(connection,instrument,timeframe,candleSeconds,candles,visible);
    const indicators = useChartCalculation(connection,instrument,timeframe,candles,settings,chartData.mode==='ready',visible);
    const chartWindow = useCallback((start:number,end:number)=>setVisibleWindow(current=>current?.key===chartKey&&current.start===start&&current.end===end?current:{key:chartKey,start,end}),[chartKey]);
    if (!chosen && section && !fallback) {
        const first = section.holdings[0]?.instrument_id ?? section.watchlist?.[0] ?? section.instruments[0] ?? '';
        if (first) setFallback(first);
    }
    const commands = useCommands(data.refresh);

    const holding = section?.holdings.find(h => h.instrument_id === instrument) ?? null;
    const orders = useMemo(() => (section?.orders ?? []).filter(order => order.instrument_id === instrument), [section, instrument]);
    const live = useRef({instrument,holding,orders,section});
    useEffect(() => { live.current={instrument,holding,orders,section}; });
    const precision = useCallback((symbol: string) => (symbol === instrument ? quote?.price_precision : null) ?? 2, [instrument, quote]);
    const wallet = section?.account?.wallet ?? null;
    const available = section?.account?.available ?? null;
    const unrealized = section?.account?.unrealized_pnl ?? null;
    // An editor belongs to one observed holding, never its replacement.
    if (levelEdit && (levelEdit.instrument !== instrument || (levelEdit.target.kind === 'position' && levelEdit.target.positionId !== holding?.position_id))) setLevelEdit(null);

    const select = (symbol: string) => {
        setChosen(symbol);
        setTicket(current => blankTicket(current.tpsl));
        setClickMode(null);
        setEntryPick(null);
        setLevelEdit(null);
    };

    if (!connection) return <div className="p-8 text-white">Connection not found</div>;
    if (!section) {
        return <ManualTradingStatus unavailable={data.unavailable} />;
    }

    const place = async (side: Side) => {
        const order = figures(ticket, quote?.price ?? null, available);
        const exits = ticket.tpsl ? levelsForOrder(ticket.levels) : [];
        const ok = await commands.run('order', () => sendManualOrder(connection, instrument, {
            action: 'manual_entry',
            side,
            amount: Number(order.quantity.toPrecision(10)),
            ...(ticket.orderType === 'limit' ? { order_type: 'limit' as const, price: order.price } : {}),
            // A binding with no value yet (an order resting before any leverage was
            // recorded) takes the one chosen here, as the panel offers it.
            ...(quote?.leverage_fixed_by && quote.leverage != null ? {} : { leverage: ticket.leverage }),
            ...(exits.length ? { exits } : {}),
        }));
        if (ok) {
            toast.show(`${side.toUpperCase()} ${instrument} ${qty(order.quantity)} — ${ticket.orderType === 'limit' ? 'resting on the venue' : 'sent'}`);
            setTicket(blankTicket(ticket.tpsl));
            setTab(ticket.orderType === 'limit' ? 'orders' : 'positions');
        } else {
            setTicket({ ...ticket, side: null });
        }
    };

    const changeExit = async (level: ManualExitLevel, change: { price?: number; fraction?: number | null }) => {
        if (level.source === 'venue') return false;
        if (!holding || live.current.instrument!==instrument || live.current.holding?.position_id!==holding.position_id || !live.current.holding.exits.some(item=>item.exit_id===level.exit_id)) return false;
        const fraction = change.fraction === undefined ? (level.quantity == null ? null : level.quantity / holding.amount) : change.fraction;
        return commands.run(`exit:${level.exit_id}`, () => setManualExit(connection, instrument, {
            exit_id: level.exit_id,
            role: level.role,
            kind: level.kind,
            price: change.price ?? level.price,
            ...(fraction == null || fraction >= 1 ? {} : { size: fraction }),
        }));
    };

    const requestLevel = (role: 'tp' | 'sl', price: number, source?: LevelSource) => {
        setClickMode(null);
        const selected = source ?? (entryPick?.role === role ? { index: entryPick.index } : undefined);
        const entryIndex = selected && 'index' in selected ? selected.index : undefined;
        const exitId = selected && 'exitId' in selected ? selected.exitId : undefined;
        setEntryPick(null);
        const existing = entryIndex != null ? ticket.levels[entryIndex] : exitId ? holding?.exits.find(level => level.exit_id === exitId) : null;
        if (selected && ('index' in selected || 'exitId' in selected) && (!existing || existing.role !== role)) return;
        const position = !(selected && 'entry' in selected) && entryIndex == null && holding;
        const full = existing ? ('full' in existing ? existing.full : existing.quantity == null) : role === 'sl';
        const percent = existing ? ('pct' in existing ? existing.pct : existing.quantity == null ? '100' : String(existing.quantity / (holding?.amount || 1) * 100)) : role === 'sl' ? '100' : '';
        setLevelEdit({
            instrument, role, price, full, percent, kind: existing?.kind ?? (role === 'sl' ? 'market' : 'limit'),
            target: position ? { kind: 'position', positionId: position.position_id, ...(exitId ? { exitId } : {}) } : { kind: 'entry', ...(entryIndex != null ? { index: entryIndex } : {}) },
        });
    };
    const saveLevel = async (level: ExitLevelInput): Promise<string | null> => {
        if (!levelEdit || levelEdit.instrument !== instrument) return 'The selected instrument changed. Choose the level again.';
        const fraction = level.size ?? 1;
        if (!Number.isFinite(level.price) || level.price <= 0 || !Number.isFinite(fraction) || fraction <= 0 || fraction > 1) return 'Choose a valid price and size.';
        const full = level.size == null || level.size >= 1;
        if (levelEdit.target.kind === 'entry') {
            const levels = [...ticket.levels];
            const index = levelEdit.target.index ?? levels.findIndex(item => item.role === level.role && (!Number(item.price) || (full && item.full)));
            const others = levels.filter((item, i) => i !== index && item.role === level.role && Number(item.price) > 0);
            if (full && others.some(item => item.full)) return 'Only one Full level per TP / SL is allowed.';
            if (!full && others.filter(item => !item.full).reduce((sum, item) => sum + Number(item.pct), 0) + fraction * 100 > 100 + 1e-9) return 'Sizes add up to more than 100%.';
            const next = { role: level.role, kind: level.kind, price: String(level.price), full, pct: String(fraction * 100) };
            if (index >= 0) levels[index] = next;
            else levels.push(next);
            setTicket({ ...ticket, side: null, tpsl: true, levels });
            return null;
        }
        if (!holding || holding.position_id !== levelEdit.target.positionId) return 'The position changed. Choose the level again.';
        const mark = quote?.mark_price ?? holding.mark_price ?? quote?.price ?? null;
        if (wouldFireNow(holding.side, level.role, mark, level.price)) return `${level.role.toUpperCase()} would fire at the current mark ${fmt(mark, precision(instrument))}.`;
        const same = managedExits(holding.exits).filter(item => item.role === level.role);
        let exitId = levelEdit.target.exitId;
        if (exitId && !same.some(item => item.exit_id === exitId)) return 'This level changed or was removed. Choose it again.';
        if (full && !exitId) exitId = same.find(item => item.quantity == null)?.exit_id;
        if (!exitId && level.role === 'tp' && !onItsSide(holding.side, 'tp', holding.average_price, level.price)) return 'New TP must be on the profitable side of the entry.';
        const others = same.filter(item => item.exit_id !== exitId);
        if (full && others.some(item => item.quantity == null)) return 'Another Full level exists. Edit that level instead.';
        const reserved = others.reduce((sum, item) => sum + (item.quantity ?? 0), 0);
        if ((full && reserved >= holding.amount) || (!full && reserved + fraction * holding.amount > holding.amount + 1e-12)) return 'Sizes exceed the position. Adjust the other levels first.';
        const failure = await commands.attempt(`level:${instrument}`, () => setManualExit(connection, instrument, {
            ...(exitId ? { exit_id: exitId } : {}), ...level, ...(full ? { size: undefined } : {}),
        }));
        if (failure === null) toast.show(`${instrument} ${level.role.toUpperCase()} request accepted. Check Positions for venue status.`);
        return failure;
    };

    const estimateLevel = (price: number, size: number | null) => {
        if (!levelEdit) return { quantity: null, pnl: null, side: null };
        const full = size === null;
        if (levelEdit.target.kind === 'position' && holding) {
            const id = levelEdit.target.exitId ?? (full ? managedExits(holding.exits).find(level => level.role === levelEdit.role && level.quantity === null)?.exit_id : undefined);
            const levels = managedExits(holding.exits).map(level => ({role:level.role,price:level.price,quantity:level.quantity}));
            const index = id ? managedExits(holding.exits).findIndex(level => level.exit_id === id) : levels.length;
            levels[index] = {role:levelEdit.role,price,quantity:full ? null : size * holding.amount};
            return {...exitEstimates(holding.side,holding.average_price,holding.amount,levels)[index],side:holding.side};
        }
        const levels = [...ticket.levels];
        const target = levelEdit.target;
        const found = target.kind === 'entry' ? target.index ?? levels.findIndex(level => level.role === levelEdit.role && (!Number(level.price) || (full && level.full))) : -1;
        const index = found < 0 ? levels.length : found;
        levels[index] = {role:levelEdit.role,kind:levelEdit.kind,price:String(price),full,pct:String((size ?? 1)*100)};
        const preview = draftPnl({...ticket,levels},quote?.price ?? null,venue.cashAccount);
        return {...preview.estimates[index],side:preview.side};
    };

    const replaceOrder = async (order: ManualOrder, change: OrderChange): Promise<OrderMove> => {
        const current = live.current.orders.find(item=>item.client_order_id===order.client_order_id);
        if (live.current.instrument!==order.instrument_id || !current || current.price!==order.price || current.amount!==order.amount || current.filled!==order.filled || current.side!==order.side || current.status!==order.status || JSON.stringify(current.exits)!==JSON.stringify(order.exits)) {
            return {ok:false,cancelled:false,reason:'The order changed. Choose it again.'};
        }
        const side: Side = order.side === 'buy' ? 'long' : 'short';
        const price = change.price ?? order.price;
        const amount = change.amount ?? order.amount - order.filled;
        const exits = order.exits;
        // What the bot would refuse is refused here, before the order resting now is touched.
        const wrong = price == null ? undefined : exits.find(level => !onItsSide(side, level.role, price, level.price));
        if (wrong) {
            return { ok: false, cancelled: false, reason: `its ${wrong.role.toUpperCase()} at ${wrong.price} would be on the wrong side of ${price}` };
        }
        if (quote?.min_quantity != null && amount + 1e-12 < quote.min_quantity) {
            return { ok: false, cancelled: false, reason: `below the venue minimum of ${quote.min_quantity}` };
        }
        if (quote?.min_notional != null && price != null && amount * price + 1e-9 < quote.min_notional) {
            return { ok: false, cancelled: false, reason: `below the venue minimum order value of ${quote.min_notional}${venue.unit ? ` ${venue.unit}` : ''}` };
        }
        const resend = async (at: number | null, size: number, attached = exits): Promise<OrderMove> => {
            if (live.current.instrument!==order.instrument_id) return {ok:false,cancelled:true,reason:'Selection changed after cancellation.',restore:()=>resend(order.price,order.amount-order.filled,order.exits)};
            let id: string | null = null;
            const { failure, refreshed } = await commands.attemptWithRefresh(`order:${order.client_order_id}`, async () => {
                const receipt = await sendManualOrder(connection, order.instrument_id, {
                    action: 'manual_entry',
                    side,
                    amount: size,
                    order_type: 'limit',
                    price: at ?? undefined,
                    exits: attached.map(level => ({ role: level.role, kind: level.kind, price: level.price, ...(level.fraction == null ? {} : { size: level.fraction }) })),
                }) as OperatorReceipt;
                const outcome = receipt?.result?.outcomes?.[0] as { client_order_id?: string } | undefined;
                id = outcome?.client_order_id ?? null;
            });
            if (failure !== null) return { ok: false, cancelled: true, reason: failure, restore: () => resend(order.price, order.amount - order.filled, order.exits) };
            // The command receipt has only an id.  Read the replacement before
            // offering Undo so its current venue state is the concurrency guard.
            const observed = refreshed?.orders?.find(item => item.client_order_id === id);
            return { ok: true, id, ...(observed?.filled === 0 ? { order: observed } : {}) };
        };
        const cancelled = await commands.attempt(`order:${order.client_order_id}`, () => cancelManualOrder(connection, order.client_order_id));
        if (cancelled !== null) return { ok: false, cancelled: false, reason: cancelled };
        return resend(price, amount);
    };

    /** A difference entered by hand for the strategy that trades the instrument, booked to it. */
    const adoptToStrategy = async (symbol: string, residual: number) => {
        const rows = await searchManualInstruments(connection, symbol).catch(() => []);
        const owner = rows.find(row => row.instrument_id === symbol)?.strategy_id;
        if (!owner) {
            toast.show(`No strategy of this run trades ${symbol}`, [], 'bad');
            return;
        }
        confirm.ask(
            <>Record {symbol} {signed(residual)} as strategy {owner}'s position? No order is sent; the strategy plans from it.</>,
            () => { void commands.run(`adopt:${symbol}`, () => adoptResidual(connection, symbol, residual, owner)); },
            'Record',
        );
    };

    const cancelAttempt = async (action: () => Promise<unknown>): Promise<string | null> => {
        try { await action(); return null; }
        catch (error) { return getErrorMessage(error, 'Cancellation failed.'); }
        finally { await data.refresh(); }
    };
    const cancelExit = (target: ManualHolding, level: ManualExitLevel) => {
        setCancelReview({key: level.exit_id, instrument: target.instrument_id,
            type: `${level.role.toUpperCase()} ${level.kind}`, side: target.side === 'long' ? 'sell' : 'buy',
            quantity: level.quantity ?? (level.source === 'venue' ? null : target.amount), price: level.price,
            identity: level.venue_order_id ?? level.client_order_id ?? level.exit_id, label: `Cancel ${level.role.toUpperCase()}`,
            confirm: async () => {
                const current = live.current.section?.holdings.find(item=>item.instrument_id===target.instrument_id);
                if (current?.position_id !== target.position_id || !current.exits.some(item => item.exit_id === level.exit_id && item.client_order_id === level.client_order_id && item.venue_order_id === level.venue_order_id && item.price === level.price && item.quantity === level.quantity && item.cancel_fingerprint === level.cancel_fingerprint)) {
                    return 'The position or order changed. Choose it again.';
                }
                return cancelAttempt(() => level.source === 'venue'
                    ? cancelVenueExit(connection, target.instrument_id, level)
                    : removeManualExit(connection, target.instrument_id, level.exit_id));
            },
        });
    };
    const cancelOrder = (order: ManualOrder) => {
        setCancelReview({key: order.client_order_id, instrument: order.instrument_id, type: order.order_type,
            side: order.side, quantity: order.amount - order.filled, price: order.price,
            identity: order.client_order_id, label: 'Confirm cancellation', confirm: async () => {
                const current = live.current.section?.orders?.find(row => row.client_order_id === order.client_order_id && row.instrument_id === order.instrument_id);
                if (!current || JSON.stringify(current) !== JSON.stringify(order)) return 'The order changed. Refresh and review it again.';
                return cancelAttempt(() => cancelManualOrder(connection, order.client_order_id));
            }});
    };
    const cancelExternal = (order: AccountOrderObservation) => {
        setCancelReview({key: `${order.order_family}:${order.venue_order_id}`, instrument: order.instrument_id,
            type: order.order_type, side: order.side, quantity: order.close_position ? null : order.quantity - order.filled_quantity,
            price: order.price > 0 ? order.price : null, identity: `${order.order_family} #${order.venue_order_id}`, label: 'Confirm cancellation', confirm: async () => {
                const current = live.current.section?.account_orders?.find(row => row.instrument_id === order.instrument_id && row.order_family === order.order_family && row.venue_order_id === order.venue_order_id);
                if (!current || current.cancel_fingerprint !== order.cancel_fingerprint) return 'The order changed. Refresh and review it again.';
                return cancelAttempt(() => cancelAccountOrder(connection, order));
            }});
    };
    const closeFromChart = () => {
        if (!holding) return;
        const target = holding;
        confirm.ask(
            <>Close manual {target.side.toUpperCase()} {qty(target.amount)} {target.instrument_id} at market?</>,
            () => {
                const current = live.current.holding;
                if (live.current.instrument !== target.instrument_id || current?.position_id !== target.position_id || current.side !== target.side || current.amount !== target.amount) {
                    toast.show('The position changed. Review its size and choose Close again.', [], 'bad'); return;
                }
                void commands.run(`close:${target.instrument_id}`, () => sendManualOrder(connection, target.instrument_id, {action:'close_position'}));
            },
            'Close position',
        );
    };

    const saveLevels = async (target: ManualHolding, draft: EditedLevel[]): Promise<string | null> => {
        const steps = levelSteps(managedExits(target.exits), draft, target.amount);
        let done = 0;
        const failure = await commands.attempt(`levels:${target.instrument_id}`, async () => {
            for (const step of steps) {
                if (step.op === 'remove') await removeManualExit(connection, target.instrument_id, step.exit_id);
                else {
                    const { exit_id, role, kind, price, size } = step;
                    await setManualExit(connection, target.instrument_id, { ...(exit_id ? { exit_id } : {}), role, kind, price, ...(size === undefined ? {} : { size }) });
                }
                done += 1;
            }
        });
        if (failure === null) return null;
        // What went through stays; the dialog shows the levels as the bot now holds them.
        return done ? `${done} of ${steps.length} changes were applied, then: ${failure}` : failure;
    };

    const fundingLeft = quote?.next_funding_at ? Math.max(0, new Date(quote.next_funding_at).getTime() - now) : null;

    return <ManualTradingView
        search={searchManualInstruments}
        readHistory={getManualHistory}
        readOrders={getAccountOrderPage}
        readQuote={getManualQuote}
        readRisk={getManualRisk}
        connection={connection}
        section={section}
        instrument={instrument}
        select={select}
        commands={commands}
        watch={(symbol, watched) => { void commands.run(`watch:${symbol}`, () => watchInstrument(connection, symbol, watched)); }}
        cancelById={id => { const order = live.current.section?.orders?.find(row => row.client_order_id === id); if (order) cancelOrder(order); }}
        reduce={(h, amount) => commands.attempt(`reduce:${h.instrument_id}`, () => sendManualOrder(connection, h.instrument_id, { action: 'manual_reduce', amount }))}
        close={h => commands.attempt(`close:${h.instrument_id}`, () => sendManualOrder(connection, h.instrument_id, { action: 'close_position' }))}
        release={h => commands.attempt(`release:${h.instrument_id}`, () => releaseManual(connection, h.instrument_id))}
        adopt={(symbol, residual) => confirm.ask(
            <>Record {symbol} {signed(residual)} as your manual position? No order is sent.</>,
            () => { void commands.run(`adopt:${symbol}`, () => adoptResidual(connection, symbol, residual)).then(ok => { if (ok) setTab('positions'); }); },
            'Record',
        )}
        cancelOrder={cancelOrder}
        cancelExternal={cancelExternal}
        setTab={setTab}
        chartData={chartData}
        timeframe={timeframe}
        setTimeframe={setTimeframe}
        settings={settings}
        saveSettings={saveSettings}
        indicators={indicators}
        fills={fills}
        quote={quote}
        holding={holding}
        venue={venue}
        fundingLeft={fundingLeft}
        entryPick={entryPick}
        clickMode={clickMode}
        setEntryPick={setEntryPick}
        setClickMode={setClickMode}
        chartKey={chartKey}
        chartWindow={chartWindow}
        candles={candles}
        candleSeconds={candleSeconds}
        orders={orders}
        ticket={ticket}
        setTicket={setTicket}
        requestLevel={requestLevel}
        changeExit={changeExit}
        cancelExit={cancelExit}
        closeFromChart={closeFromChart}
        replaceOrder={replaceOrder}
        toast={toast}
        tab={tab}
        precision={precision}
        saveLevels={saveLevels}
        confirm={confirm}
        adoptToStrategy={adoptToStrategy}
        available={available}
        wallet={wallet}
        unrealized={unrealized}
        blocks={blocks}
        place={place}
        levelEdit={levelEdit}
        estimateLevel={estimateLevel}
        saveLevel={saveLevel}
        setLevelEdit={setLevelEdit}
        cancelReview={cancelReview}
        setCancelReview={setCancelReview}
    />;
};


/** A signed difference as the confirmation names it: its side, then its size. */
const signed = (residual: number) => (
    <><b className={residual > 0 ? 'text-green-400' : 'text-red-400'}>{residual > 0 ? 'LONG' : 'SHORT'}</b> {qty(Math.abs(residual))}</>
);
