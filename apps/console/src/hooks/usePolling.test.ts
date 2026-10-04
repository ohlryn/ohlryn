import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { usePolling } from './usePolling';
import { StrictMode } from 'react';
import { setPageVisibility } from '../test/pageVisibility';

describe('usePolling', () => {
    afterEach(() => {
        vi.useRealTimers();
    });

    it('StrictMode 재실행 중 취소된 즉시 poll은 요청하지 않는다', async () => {
        vi.useFakeTimers();
        const callback = vi.fn().mockResolvedValue(undefined);

        renderHook(() => usePolling(callback, 1_000, true, true), { wrapper: StrictMode });
        await act(async () => {
            await vi.advanceTimersByTimeAsync(0);
        });

        expect(callback).toHaveBeenCalledTimes(1);
    });

    it('immediate 옵션이면 mount 직후 실행하고 완료 후 다음 poll을 예약한다', async () => {
        vi.useFakeTimers();
        const callback = vi.fn().mockResolvedValue(undefined);

        renderHook(() => usePolling(callback, 1_000, true, true));

        await act(async () => {
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(callback).toHaveBeenCalledTimes(1);

        await act(async () => {
            await vi.advanceTimersByTimeAsync(1_000);
        });
        expect(callback).toHaveBeenCalledTimes(2);
    });

    it('rerender 뒤에는 최신 callback을 실행한다', async () => {
        vi.useFakeTimers();
        const first = vi.fn().mockResolvedValue(undefined);
        const second = vi.fn().mockResolvedValue(undefined);

        const { rerender } = renderHook(
            ({ callback }) => usePolling(callback, 1_000),
            { initialProps: { callback: first } },
        );
        rerender({ callback: second });

        await act(async () => {
            await vi.advanceTimersByTimeAsync(1_000);
        });

        expect(first).not.toHaveBeenCalled();
        expect(second).toHaveBeenCalledTimes(1);
    });

    it('immediate polling의 callback이 바뀌면 새 대상을 즉시 갱신한다', async () => {
        vi.useFakeTimers();
        const first = vi.fn().mockResolvedValue(undefined);
        const second = vi.fn().mockResolvedValue(undefined);

        const { rerender } = renderHook(
            ({ callback }) => usePolling(callback, 10_000, true, true),
            { initialProps: { callback: first } },
        );
        await act(async () => {
            await vi.advanceTimersByTimeAsync(0);
        });

        rerender({ callback: second });
        await act(async () => {
            await vi.advanceTimersByTimeAsync(0);
        });

        expect(first).toHaveBeenCalledTimes(1);
        expect(second).toHaveBeenCalledTimes(1);
    });

    it('숨긴 탭에서는 호출하지 않고 다시 보이면 즉시 1회 갱신한다', async () => {
        vi.useFakeTimers();
        const callback = vi.fn().mockResolvedValue(undefined);

        renderHook(() => usePolling(callback, 1_000));
        setPageVisibility('hidden');
        await act(async () => {
            await vi.advanceTimersByTimeAsync(60_000);
        });
        expect(callback).not.toHaveBeenCalled();

        setPageVisibility('visible');
        await act(async () => {
            await vi.advanceTimersByTimeAsync(0);
        });
        expect(callback).toHaveBeenCalledTimes(1);
    });

    it('언마운트하면 타이머가 남지 않는다', async () => {
        vi.useFakeTimers();
        const callback = vi.fn().mockResolvedValue(undefined);

        const { unmount } = renderHook(() => usePolling(callback, 1_000, true, true));
        await act(async () => {
            await vi.advanceTimersByTimeAsync(0);
        });
        unmount();

        expect(vi.getTimerCount()).toBe(0);
        setPageVisibility('hidden');
        setPageVisibility('visible');
        await act(async () => {
            await vi.advanceTimersByTimeAsync(10_000);
        });
        expect(callback).toHaveBeenCalledTimes(1);
    });
});
