import { useCallback, useState } from 'react';
import type { BotConnection } from '../store/connectionStore';
import type { Candle, EntryBlock, ManualQuote, ManualSection } from '../types';
import { getEntryBlocks, getManual, getManualCandles, getManualQuote } from '../services/api';
import { usePolling } from '../hooks/usePolling';
import { getErrorMessage, isAbortError } from '../utils/errors';

const SECTION_MS = 5_000;
const QUOTE_MS = 5_000;
const CANDLES_MS = 15_000;

/** Everything the Manual screen reads, kept fresh while it is open. */
export function useManualData(connection: BotConnection | undefined, instrument: string, timeframe: string) {
    const [section, setSection] = useState<ManualSection | null>(null);
    const [blocks, setBlocks] = useState<EntryBlock[]>([]);
    const [unavailable, setUnavailable] = useState<string | null>(null);
    // Each held with the instrument (and timeframe) it is for, so a switch never
    // shows the last instrument's numbers under the new one's name.
    const [quoteState, setQuote] = useState<{ key: string; quote: ManualQuote | null }>({ key: '', quote: null });
    const [candleState, setCandles] = useState<{ key: string; rows: Candle[] }>({ key: '', rows: [] });

    const loadSection = useCallback(async () => {
        if (!connection) return;
        try {
            const [manual, entryBlocks] = await Promise.all([
                getManual(connection),
                getEntryBlocks(connection).catch(() => [] as EntryBlock[]),
            ]);
            setSection(manual);
            setBlocks(entryBlocks);
            setUnavailable(null);
        } catch (error) {
            if (!isAbortError(error)) setUnavailable(getErrorMessage(error, 'The bot has not reported its account yet.'));
        }
    }, [connection]);
    usePolling(loadSection, SECTION_MS, !!connection, true);

    const loadQuote = useCallback(async () => {
        if (!connection || !instrument) return;
        try {
            setQuote({ key: instrument, quote: await getManualQuote(connection, instrument) });
        } catch (error) {
            if (!isAbortError(error)) setQuote({ key: instrument, quote: null });
        }
    }, [connection, instrument]);
    usePolling(loadQuote, QUOTE_MS, !!connection && !!instrument, true);

    const loadCandles = useCallback(async () => {
        if (!connection || !instrument) return;
        const key = `${instrument}:${timeframe}`;
        try {
            setCandles({ key, rows: await getManualCandles(connection, instrument, timeframe, 300) });
        } catch (error) {
            if (!isAbortError(error)) setCandles(current => (current.key === key ? current : { key, rows: [] }));
        }
    }, [connection, instrument, timeframe]);
    usePolling(loadCandles, CANDLES_MS, !!connection && !!instrument, true);

    const quote = quoteState.key === instrument ? quoteState.quote : null;
    const candles = candleState.key === `${instrument}:${timeframe}` ? candleState.rows : [];
    return { section, blocks, quote, candles, unavailable, refresh: loadSection, refreshQuote: loadQuote };
}

export type CommandStatus = { key: string; state: 'sending' } | { key: string; state: 'failed'; message: string };

/**
 * Runs one operator command at a time per key and says what came of it. A
 * receipt that comes back `completed` means the bot sent the order, not that
 * the venue filled it -- that shows up in the orders and positions it reads.
 */
export function useCommands(after: () => Promise<void> | void) {
    const [statuses, setStatuses] = useState<Record<string, CommandStatus>>({});
    /** Null when it went through, otherwise why not -- for a dialog that must say so itself. */
    const attempt = useCallback(async (key: string, command: () => Promise<unknown>): Promise<string | null> => {
        setStatuses(current => ({ ...current, [key]: { key, state: 'sending' } }));
        try {
            await command();
            setStatuses(current => {
                const next = { ...current };
                delete next[key];
                return next;
            });
            return null;
        } catch (error) {
            const message = getErrorMessage(error, 'Command failed.');
            setStatuses(current => ({ ...current, [key]: { key, state: 'failed', message } }));
            return message;
        } finally {
            await after();
        }
    }, [after]);
    const run = useCallback(async (key: string, command: () => Promise<unknown>): Promise<boolean> => (await attempt(key, command)) === null, [attempt]);
    const failure = (key: string) => {
        const status = statuses[key];
        return status?.state === 'failed' ? status.message : null;
    };
    const sending = (key: string) => statuses[key]?.state === 'sending';
    /** Every standing refusal of the commands whose keys start with one of `prefixes`. */
    const failures = (...prefixes: string[]) => Object.values(statuses).flatMap(status =>
        status.state === 'failed' && prefixes.some(prefix => status.key.startsWith(prefix)) ? [{ key: status.key, message: status.message }] : []);
    const clear = (key: string) => setStatuses(current => {
        const next = { ...current };
        delete next[key];
        return next;
    });
    return { run, attempt, failure, failures, sending, clear };
}
