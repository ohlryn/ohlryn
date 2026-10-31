/**
 * The arithmetic of the Manual screen, kept apart from React so it can be read
 * and tested on its own. Nothing here sends anything; the bot re-checks every
 * rule it can, and these checks exist so a button is not offered for an order
 * the bot would refuse.
 */
import type { AccountOrderObservation, EntryBlock, ManualExitLevel, ManualHolding, ManualQuote } from '../types';

export const openAccountOrder = (row: AccountOrderObservation) => !['filled', 'canceled', 'cancelled', 'expired', 'rejected'].includes(row.status.toLowerCase());

/** Old servers may still return terminal desired levels; never show them as protection. */
export const visibleExits = (levels: ManualExitLevel[]) => levels.filter(level =>
    !['canceled', 'cancelled', 'expired', 'filled', 'rejected'].includes(level.order_status?.toLowerCase() ?? ''),
);
export const managedExits = (levels: ManualExitLevel[]) => visibleExits(levels).filter(level => level.source !== 'venue');

/** This connector's explicitly linear, fixed-quantity Manual allocation only. */
export function holdingExitPnl(holding: ManualHolding, level: ManualExitLevel): number | null {
    const multiplier = holding.contract_multiplier;
    const amount = level.quantity ?? (level.source === 'venue' ? null : holding.amount);
    if (holding.pnl_model !== 'linear' || !holding.settlement_currency || !Number.isFinite(holding.amount) || holding.amount <= 0 || multiplier == null || !Number.isFinite(multiplier) || multiplier <= 0
        || amount == null || amount > holding.amount || amount <= 0) return null;
    const gross = exitPnl(holding.side, holding.average_price, level.price, amount);
    return gross == null ? null : gross * multiplier;
}

export type Side = 'long' | 'short';

/** A closing level as the order panel drafts it, before the entry it rides on exists. */
export interface DraftLevel {
    role: 'tp' | 'sl';
    /** TP: `limit` rests at its price, `market` fires there. SL is always a stop market. */
    kind: 'limit' | 'market';
    price: string;
    full: boolean;
    /** Share of the entry, in percent, when not Full. */
    pct: string;
}

export const newLevel = (role: 'tp' | 'sl', full = true, pct = 100): DraftLevel => ({
    role,
    kind: role === 'tp' ? 'limit' : 'market',
    price: '',
    full,
    pct: String(pct),
});

export const fmt = (value: number | null | undefined, digits = 2): string =>
    value == null || !Number.isFinite(value)
        ? '—'
        : value.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });

/** Quantities as the venue states them: no trailing zeros, no float noise. */
export const qty = (value: number | null | undefined): string =>
    value == null || !Number.isFinite(value) ? '—' : String(Number(value.toPrecision(10)));

export const base = (instrument: string) => instrument.split('/')[0];

export interface ExitEstimate { quantity: number | null; pnl: number | null }
export interface PricedExit { role: 'tp' | 'sl'; price: number; quantity: number | null }
const validPositive = (value: number | null): value is number => value != null && Number.isFinite(value) && value > 0;

/** Gross price-difference estimate in settlement currency, never leveraged twice. */
export const exitPnl = (side: Side | null, entry: number | null, price: number | null, quantity: number | null): number | null => {
    if (!side || !validPositive(entry) || !validPositive(price) || !validPositive(quantity)) return null;
    const value = (price - entry) * (side === 'long' ? 1 : -1) * quantity;
    return Number.isFinite(value) ? value : null;
};

/** Mirrors manual_exits.plan: fixed sizes nearest entry first, then Full remainder, per role. */
export function exitEstimates(side: Side | null, entry: number, total: number, levels: PricedExit[]): ExitEstimate[] {
    const result: ExitEstimate[] = levels.map(() => ({ quantity: null, pnl: null }));
    if (!validPositive(entry) || !validPositive(total)) return result;
    for (const role of ['tp', 'sl'] as const) {
        const active = levels.map((level, index) => ({ ...level, index })).filter(level => level.role === role && level.price !== 0);
        if (active.some(level => !validPositive(level.price) || (level.quantity !== null && !validPositive(level.quantity))) || active.filter(level => level.quantity === null).length > 1) continue;
        let room = total;
        const fixed = active.filter(level => level.quantity !== null).sort((a,b) => Math.abs(a.price-entry)-Math.abs(b.price-entry));
        for (const level of [...fixed, ...active.filter(level => level.quantity === null)]) {
            const quantity = Math.max(0, Math.min(level.quantity ?? room, room));
            result[level.index] = { quantity, pnl: exitPnl(side, entry, level.price, quantity) };
            room = Math.max(0, room - quantity);
        }
    }
    return result;
}

/** The existing SL-risk direction assumption, shared by every new-entry estimate. */
export function draftPnl(ticket: TicketState, last: number | null, cashAccount = false) {
    const { price: entry, quantity } = figures(ticket, last, null);
    const sl = ticket.levels.find(level => level.role === 'sl' && validPositive(Number(level.price)));
    const tp = ticket.levels.find(level => level.role === 'tp' && validPositive(Number(level.price)));
    const hint = sl ?? tp;
    const side: Side | null = ticket.side ?? (cashAccount ? 'long' : !hint || !validPositive(entry) || Number(hint.price) === entry ? null : (hint.role === 'sl' ? Number(hint.price) < entry : Number(hint.price) > entry) ? 'long' : 'short');
    const levels = ticket.levels.map(level => {
        const price = Number(level.price);
        const valid = side && validPositive(price) && price !== entry && onItsSide(side,level.role,entry,price);
        return {role:level.role,price,quantity:!valid ? NaN : level.full ? null : Number(level.pct)>0 && Number(level.pct)<=100 ? quantity*Number(level.pct)/100 : NaN};
    });
    for (const role of ['tp', 'sl'] as const) {
        const fixed = levels.filter(level => level.role === role && level.price !== 0 && level.quantity !== null);
        if (fixed.reduce((sum, level) => sum + (level.quantity ?? 0), 0) > quantity + 1e-9) fixed.forEach(level => { level.quantity = NaN; });
    }
    return { side, entry, quantity, estimates: exitEstimates(side, entry, quantity, levels) };
}

export const pnlLabel = (pnl: number | null, unit: string) => `Est. PnL ${pnl != null && pnl > 0 ? '+' : ''}${fmt(pnl)}${unit ? ` ${unit}` : ''}`;

/**
 * What the stops would cost if they fired. Fixed stops keep their quantity
 * nearest the entry first, and a Full stop takes what is left -- the same
 * plan the bot sends and records (`manual_exits.plan`, `manual_risk.stop_risk`).
 * Negative is a profit locked.
 */
export function stopRisk(
    side: Side,
    entry: number,
    quantity: number,
    stops: { price: number; full: boolean; quantity: number }[],
): { amount: number; coverage: number } | null {
    if (!(quantity > 0) || stops.length === 0) return null;
    const sign = side === 'long' ? 1 : -1;
    let amount = 0;
    let room = quantity;
    const fixed = stops.filter(stop => !stop.full).sort((a, b) => Math.abs(a.price - entry) - Math.abs(b.price - entry));
    for (const stop of fixed) {
        const take = Math.min(stop.quantity, room);
        amount += (entry - stop.price) * sign * take;
        room -= take;
    }
    for (const stop of stops.filter(item => item.full)) {
        if (room <= 0) break;
        amount += (entry - stop.price) * sign * room;
        room = 0;
    }
    return { amount, coverage: Math.min((quantity - room) / quantity, 1) };
}

/** Whether a level at `price` sits on its own side of `entry` for a holding on `side`. */
export const onItsSide = (side: Side, role: 'tp' | 'sl', entry: number, price: number): boolean =>
    (role === 'tp') === (side === 'long' ? price > entry : price < entry);

/** Whether a level moved to `price` would fire at once against the mark. */
export const wouldFireNow = (side: Side, role: 'tp' | 'sl', mark: number | null, price: number): boolean => {
    if (mark == null || !(mark > 0)) return false;
    if (price === mark) return true;
    const favourable = side === 'long' ? price > mark : price < mark;
    return (role === 'tp') !== favourable;
};

export interface TicketState {
    side: Side | null;
    orderType: 'limit' | 'market';
    price: string;
    size: string;
    unit: 'base' | 'usdt';
    leverage: number;
    tpsl: boolean;
    levels: DraftLevel[];
}

export interface TicketFigures {
    /** The price the order is sized and checked at: its limit, or the last price. */
    price: number;
    quantity: number;
    notional: number;
    margin: number;
    /** The largest quantity the available margin covers at this leverage. */
    max: number;
}

export function figures(ticket: TicketState, last: number | null, available: number | null): TicketFigures {
    const price = ticket.orderType === 'limit' ? Number(ticket.price) : last ?? 0;
    let quantity = Number(ticket.size) || 0;
    if (ticket.unit === 'usdt') quantity = price > 0 ? quantity / price : 0;
    const notional = quantity * price;
    const margin = ticket.leverage > 0 ? notional / ticket.leverage : notional;
    const max = price > 0 && available != null ? (available * ticket.leverage) / price : 0;
    return { price, quantity, notional, margin, max };
}

/** The operator-covering block in force on this instrument, if there is one. */
export const operatorBlock = (blocks: EntryBlock[] | undefined, instrument: string): EntryBlock | undefined =>
    (blocks ?? []).find(block =>
        block.status === 'active'
        && block.include_operator
        && (block.scope === 'bot' || (block.scope === 'instrument' && block.target === instrument)),
    );

/** Why this order may not be offered for `side`, or null. */
export function refusal(
    side: Side,
    ticket: TicketState,
    figuresNow: TicketFigures,
    quote: ManualQuote | null,
    available: number | null,
    blocks: EntryBlock[] | undefined,
    instrument: string,
    venue: { unit: string; cashAccount: boolean } = { unit: 'USDT', cashAccount: false },
): string | null {
    const block = operatorBlock(blocks, instrument);
    if (block) return `Entries are blocked ${block.ends_at ? `until ${new Date(block.ends_at).toLocaleString()}` : 'until lifted'}${block.reason ? ` (${block.reason})` : ''}`;
    if (quote && !quote.tradable) return `This instrument cannot be traded here (${quote.refusal})`;
    if (ticket.orderType === 'limit' && !(figuresNow.price > 0)) return 'Set a limit price or click the chart';
    if (!(figuresNow.quantity > 0)) return 'Enter a size';
    if (quote?.min_quantity != null && figuresNow.quantity + 1e-12 < quote.min_quantity) {
        return `Below the venue minimum of ${quote.min_quantity} ${base(instrument)}`;
    }
    if (quote?.min_notional != null && figuresNow.notional + 1e-9 < quote.min_notional) {
        return `Below the venue minimum order value of ${quote.min_notional}${venue.unit ? ` ${venue.unit}` : ''}`;
    }
    if (available != null && figuresNow.margin > available) {
        return venue.cashAccount ? 'Not enough available cash' : 'Not enough available margin';
    }
    if (ticket.tpsl) {
        for (const role of ['tp', 'sl'] as const) {
            const levels = ticket.levels.filter(level => level.role === role);
            const share = levels.filter(level => !level.full).reduce((sum, level) => sum + (Number(level.pct) || 0), 0);
            if (share > 100) return `${role.toUpperCase()} sizes add up to ${share}% — at most 100%`;
            if (levels.filter(level => level.full).length > 1) return `Only one ${role.toUpperCase()} level can be Full`;
            for (const [index, level] of levels.entries()) {
                const price = Number(level.price);
                if (!price) continue;
                if (!level.full && !(Number(level.pct) > 0)) return `${role.toUpperCase()}${levels.length > 1 ? index + 1 : ''} needs a size`;
                if (!onItsSide(side, role, figuresNow.price, price)) {
                    const above = side === 'long' ? role === 'tp' : role === 'sl';
                    return `For a ${side}, ${role === 'tp' ? 'take profit' : 'stop loss'} goes ${above ? 'above' : 'below'} the entry`;
                }
            }
        }
    }
    return null;
}

/**
 * Where cross margin would liquidate this position, roughly: the move that
 * eats the margin it posts plus what is free. An estimate -- the venue's
 * figure also counts every other position, fees and the maintenance margin.
 */
export function estimatedLiquidation(side: Side, entry: number, quantity: number, margin: number, available: number | null): number | null {
    if (!(quantity > 0) || !(entry > 0) || available == null) return null;
    const room = (margin + available) / quantity;
    const price = side === 'long' ? entry - room : entry + room;
    return price > 0 ? price : null;
}

/**
 * Unrealized PnL after what the holding has cost so far. Fees and funding
 * follow the cost ledger's sign: positive was paid, negative received.
 */
export const netPnl = (holding: Pick<ManualHolding, 'unrealized_pnl' | 'fees' | 'funding_fee' | 'fees_confirmed'>): number | null =>
    holding.unrealized_pnl == null || holding.fees_confirmed === false ? null : holding.unrealized_pnl - holding.fees - holding.funding_fee;

/** The margin the bot keeps over a venue's minimum order value (`decrease_sizing.NOTIONAL_HEADROOM`). */
export const NOTIONAL_HEADROOM = 1.1;

/**
 * Whether reducing `held` by `amount` leaves a remainder too small to close
 * on its own. The bot then closes the whole holding (`decrease_sizing.leaves_dust`)
 * -- a remainder nobody could close is not left behind -- so the dialog says so
 * before it is sent.
 */
export function reduceCloses(
    amount: number, held: number, price: number | null,
    minQuantity: number | null | undefined, minNotional: number | null | undefined,
): boolean {
    const left = held - amount;
    if (left <= 1e-12) return true;
    if (minQuantity != null && left + 1e-12 < minQuantity) return true;
    return minNotional != null && price != null && price > 0 && left * price < minNotional * NOTIONAL_HEADROOM;
}

/** "Full", or the share of `held` a fixed level covers. */
export const sizeLabel = (level: Pick<ManualExitLevel, 'quantity'>, held: number): string =>
    level.quantity == null ? 'Full' : `${held > 0 ? Math.round((level.quantity / held) * 100) : 0}%`;

/** The closing levels as the order command carries them. */
export const levelsForOrder = (levels: DraftLevel[]) =>
    levels
        .filter(level => Number(level.price) > 0 && (level.full || Number(level.pct) > 0))
        .map(level => ({
            role: level.role,
            kind: level.role === 'sl' ? ('market' as const) : level.kind,
            price: Number(level.price),
            ...(level.full || Number(level.pct) >= 100 ? {} : { size: Number(level.pct) / 100 }),
        }));

/** A closing level as the edit dialog leaves it: an existing one by its id, or a new one. */
export interface EditedLevel { exit_id?: string; role: 'tp' | 'sl'; kind: 'limit' | 'market'; price: string; full: boolean; pct: string }

export type LevelStep =
    | { op: 'remove'; exit_id: string }
    | { op: 'set'; exit_id?: string; role: 'tp' | 'sl'; kind: 'limit' | 'market'; price: number; size?: number };

/**
 * The commands that turn the levels the bot holds into the edited ones, in an
 * order each of them is accepted in. The bot checks every command on its own:
 * a side's fixed shares may not exceed the holding and only one level may be
 * Full. So shrinking comes first, take profits go before stops are touched, a
 * replacement stop is added before the old one goes whenever it fits beside
 * it -- the holding keeps a stop throughout -- and only what cannot fit waits
 * for the removals.
 */
export function levelSteps(current: ManualExitLevel[], draft: EditedLevel[], amount: number): LevelStep[] {
    const byId = new Map(current.map(level => [level.exit_id, level]));
    const quantityOf = (size: number | undefined) => (size === undefined ? null : size * amount);
    const wanted = draft
        .filter(level => Number(level.price) > 0)
        .map(level => ({
            // An id the bot no longer holds -- a save that stopped half way -- is a new level.
            exit_id: level.exit_id && byId.has(level.exit_id) ? level.exit_id : undefined,
            role: level.role,
            kind: level.role === 'sl' ? ('market' as const) : level.kind,
            price: Number(level.price),
            size: level.full || Number(level.pct) >= 100 ? undefined : Number(level.pct) / 100,
        }));
    const kept = new Set(wanted.map(level => level.exit_id).filter(Boolean));
    const unchanged = (level: (typeof wanted)[number]) => {
        const before = level.exit_id ? byId.get(level.exit_id) : undefined;
        if (!before) return false;
        const sameSize = before.quantity == null
            ? level.size === undefined
            : level.size !== undefined && Math.abs(before.quantity / amount - level.size) < 0.005;
        return before.price === level.price && before.kind === level.kind && sameSize;
    };
    // Whether a change adds to what its side holds as the bot counts it: a fixed
    // share that is new or larger, or a Full that was not one. A Full turned into
    // a share adds that share to the fixed sum, though the level covers less.
    const grows = (level: (typeof wanted)[number]) => {
        const before = level.exit_id ? byId.get(level.exit_id) : undefined;
        if (!before) return true;
        const after = quantityOf(level.size);
        if (after === null) return before.quantity !== null;
        return before.quantity === null || after > before.quantity + 1e-12;
    };
    // The levels as the bot holds them after each step, to know what it would accept.
    const live = new Map<string, { role: 'tp' | 'sl'; quantity: number | null }>(
        current.map(level => [level.exit_id, { role: level.role, quantity: level.quantity }]),
    );
    const fits = (role: 'tp' | 'sl', quantity: number | null, except?: string) => {
        const others = [...live].filter(([id, level]) => level.role === role && id !== except).map(([, level]) => level);
        if (quantity === null) return !others.some(level => level.quantity === null);
        return others.reduce((sum, level) => sum + (level.quantity ?? 0), 0) + quantity <= amount + 1e-9;
    };
    const steps: LevelStep[] = [];
    const set = (level: (typeof wanted)[number]) => {
        steps.push({ op: 'set', ...(level.exit_id ? { exit_id: level.exit_id } : {}), role: level.role, kind: level.kind, price: level.price, ...(level.size === undefined ? {} : { size: level.size }) });
        live.set(level.exit_id ?? `new-${steps.length}`, { role: level.role, quantity: quantityOf(level.size) });
    };
    const remove = (role: 'tp' | 'sl') => {
        for (const level of current) {
            if (level.role !== role || kept.has(level.exit_id)) continue;
            steps.push({ op: 'remove', exit_id: level.exit_id });
            live.delete(level.exit_id);
        }
    };
    // Send whatever fits now, again and again: one change can make room for another.
    const drain = (pending: typeof wanted) => {
        let left = pending;
        for (let progressed = true; progressed;) {
            progressed = false;
            for (const level of left) {
                if (!fits(level.role, quantityOf(level.size), level.exit_id)) continue;
                set(level);
                left = left.filter(item => item !== level);
                progressed = true;
            }
        }
        return left;
    };
    const changes = wanted.filter(level => !unchanged(level));
    changes.filter(level => !grows(level)).forEach(set);
    remove('tp');
    const later = drain(changes.filter(grows));
    remove('sl');
    // What still does not fit is sent as drafted; the bot says why it will not take it.
    drain(later).forEach(set);
    return steps;
}

export const SOURCE_LABEL: Record<string, string> = {
    dashboard: 'Dashboard',
    venue_app: 'Exchange app (auto)',
    registered: 'Operator confirmed',
    released: 'Released',
    exit_fill: 'Exit fill',
    unknown: '—',
};
