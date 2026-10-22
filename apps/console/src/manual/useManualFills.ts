import { useEffect, useState } from 'react';
import type { BotConnection } from '../store/connectionStore';
import type { Candle, ManualFillPage } from '../types';
import { getManualChartFills } from '../services/api';
import { getErrorMessage, isAbortError } from '../utils/errors';
import { candleEnd } from './tradeHistory';

const empty = { key: '', page: null as ManualFillPage | null, error: null as string | null, loading: false };
export function useManualFills(connection: BotConnection | undefined, instrument: string, timeframe: string, seconds: number, candles: Candle[], visible?: {start:number;end:number}) {
    const preferenceKey = `manual-fills:${connection?.id}:${connection?.url}`;
    const [preference, setPreference] = useState({key:'',enabled:false});
    let enabled = preference.enabled;
    if (preference.key !== preferenceKey) {
        try { enabled = localStorage.getItem(preferenceKey) === 'true'; } catch { enabled = false; }
        setPreference({key:preferenceKey,enabled});
    }
    const toggle = () => {
        setPreference({key:preferenceKey,enabled:!enabled});
        try { localStorage.setItem(preferenceKey,String(!enabled)); } catch { /* Session only. */ }
    };
    const first = visible?.start ?? candles.at(-5000)?.time ?? candles[0]?.time;
    const last = visible?.end ?? candles.at(-1)?.time;
    const start = first == null ? undefined : Math.floor(first);
    const end = last == null ? undefined : Math.ceil(candleEnd(last,seconds,timeframe));
    const key = `${preferenceKey}:${instrument}:${timeframe}:${start}:${end}:${enabled}`;
    const [state,setState] = useState(empty);
    const [revision,setRevision] = useState(0);
    useEffect(() => {
        if (!enabled || !connection || !instrument || start == null || end == null || start >= end) return;
        const controller = new AbortController();
        let busy = false;
        const refresh = async () => {
            if (busy || controller.signal.aborted) return;
            busy = true;
            setState(previous => ({...previous,key,page:previous.key===key?previous.page:null,loading:true,error:null}));
            try {
                const page = await getManualChartFills(connection,instrument,start,end,controller.signal);
                if (!controller.signal.aborted) setState({key,page,error:null,loading:false});
            } catch (error) {
                if (!controller.signal.aborted && !isAbortError(error)) {
                    const status = (error as {response?:{status?:number}})?.response?.status;
                    setState({key,page:null,loading:false,error:status===404?'Trade history unavailable on this server.':getErrorMessage(error,'Trade history could not be read.')});
                }
            } finally { busy = false; }
        };
        const debounce = setTimeout(() => void refresh(),200);
        const interval = setInterval(() => void refresh(),10000);
        return () => {controller.abort();clearTimeout(debounce);clearInterval(interval);};
    },[connection,instrument,timeframe,enabled,start,end,key,revision]);
    const current = state.key===key ? state : empty;
    return {...current,enabled,toggle,retry:()=>setRevision(value=>value+1)};
}
