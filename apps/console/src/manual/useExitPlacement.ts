import { useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent, type RefObject } from 'react';
import type { IChartApi, ISeriesApi } from 'lightweight-charts';

export type PlacementTarget = 'position' | 'entry';
export interface ExitPlacement {
    role: 'tp' | 'sl';
    target: PlacementTarget;
    price: number;
    moved: boolean;
}

/** A gesture proposes one level; the price/size editor decides whether to save it. */
export function useExitPlacement(input: {
    instrument: string;
    precision: number;
    chart: RefObject<IChartApi | null>;
    series: RefObject<ISeriesApi<'Candlestick'> | null>;
    container: RefObject<HTMLDivElement | null>;
    binding: (target: PlacementTarget) => string;
    propose: (role: 'tp' | 'sl', price: number, target: PlacementTarget) => void;
    clearClickMode: () => void;
}) {
    const latest = useRef(input);
    useEffect(() => { latest.current = input; });
    const active = useRef<(ExitPlacement & { pointerId: number; y0: number; binding: string }) | null>(null);
    const consumedClick = useRef(false);
    const [preview, setPreview] = useState<(ExitPlacement & {binding:string}) | null>(null);
    const cancel = useCallback(() => {
        if (active.current) {
            latest.current.chart.current?.applyOptions({handleScroll:true,handleScale:true});
            consumedClick.current = true;
        }
        active.current = null;
        setPreview(null);
    }, []);
    useEffect(() => {
        const move = (event: PointerEvent) => {
            const gesture = active.current;
            const {series, container, precision, binding} = latest.current;
            if (!gesture || event.pointerId !== gesture.pointerId) return;
            if (binding(gesture.target) !== gesture.binding) { cancel(); return; }
            if (!gesture.moved && Math.abs(event.clientY - gesture.y0) <= 4) return;
            const element = container.current;
            if (!element || !series.current) return;
            const box = element.getBoundingClientRect();
            if (box.height > 0 && (event.clientY < box.top || event.clientY > box.bottom)) return;
            const price = series.current.coordinateToPrice(event.clientY - box.top);
            if (price == null || !Number.isFinite(price) || price <= 0) return;
            gesture.price = Number(Number(price).toFixed(precision));
            gesture.moved = true;
            setPreview({...gesture});
        };
        const up = (event: PointerEvent) => {
            const gesture = active.current;
            if (!gesture || event.pointerId !== gesture.pointerId) return;
            const {container, binding, propose} = latest.current;
            const box = container.current?.getBoundingClientRect();
            const valid = binding(gesture.target) === gesture.binding
                && !(box && box.height > 0 && (event.clientY < box.top || event.clientY > box.bottom));
            const moved = gesture.moved;
            cancel();
            consumedClick.current = moved || !valid;
            if (moved && valid) propose(gesture.role, gesture.price, gesture.target);
        };
        const key = (event: KeyboardEvent) => { if (event.key === 'Escape') cancel(); };
        window.addEventListener('pointermove', move);
        window.addEventListener('pointerup', up);
        window.addEventListener('pointercancel', cancel);
        window.addEventListener('blur', cancel);
        window.addEventListener('keydown', key);
        return () => {
            window.removeEventListener('pointermove', move);
            window.removeEventListener('pointerup', up);
            window.removeEventListener('pointercancel', cancel);
            window.removeEventListener('blur', cancel);
            window.removeEventListener('keydown', key);
        };
    }, [cancel]);
    useEffect(() => {
        const gesture = active.current;
        if (gesture && input.binding(gesture.target) !== gesture.binding) {
            const frame = requestAnimationFrame(() => { if (active.current === gesture) cancel(); });
            return () => cancelAnimationFrame(frame);
        }
    });
    const start = (role: 'tp' | 'sl', target: PlacementTarget, price: number, event: ReactPointerEvent) => {
        if (event.button !== 0 || active.current || !Number.isFinite(price) || price <= 0) return;
        event.preventDefault(); event.stopPropagation();
        consumedClick.current = false;
        latest.current.clearClickMode();
        active.current = {role,target,price,moved:false,pointerId:event.pointerId,y0:event.clientY,binding:latest.current.binding(target)};
        latest.current.chart.current?.applyOptions({handleScroll:false,handleScale:false});
    };
    const click = (role: 'tp' | 'sl', target: PlacementTarget, price: number) => {
        if (!consumedClick.current) latest.current.propose(role, price, target);
        consumedClick.current = false;
    };
    return {preview:preview && preview.binding === input.binding(preview.target) ? preview : null, start, click, cancel};
}
