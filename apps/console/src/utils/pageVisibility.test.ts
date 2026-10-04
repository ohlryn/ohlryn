import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { setPageVisibility } from '../test/pageVisibility';
import { startVisiblePolling } from './pageVisibility';

describe('startVisiblePolling', () => {
    beforeEach(() => { vi.useFakeTimers(); });
    afterEach(() => { vi.useRealTimers(); });

    it('숨긴 탭에서는 호출하지 않고 다시 보이면 즉시 1회 갱신한 뒤 원래 주기로 돈다', async () => {
        const callback = vi.fn().mockResolvedValue(undefined);
        const stop = startVisiblePolling(callback, 1_000, true);
        await vi.advanceTimersByTimeAsync(0);
        expect(callback).toHaveBeenCalledTimes(1);

        setPageVisibility('hidden');
        await vi.advanceTimersByTimeAsync(60_000);
        expect(callback).toHaveBeenCalledTimes(1);

        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(0);
        expect(callback).toHaveBeenCalledTimes(2);

        await vi.advanceTimersByTimeAsync(1_000);
        expect(callback).toHaveBeenCalledTimes(3);
        stop();
    });

    it('숨긴 채 시작하면 보일 때까지 호출하지 않는다', async () => {
        setPageVisibility('hidden');
        const callback = vi.fn().mockResolvedValue(undefined);
        const stop = startVisiblePolling(callback, 1_000, true);

        await vi.advanceTimersByTimeAsync(60_000);
        expect(callback).not.toHaveBeenCalled();

        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(0);
        expect(callback).toHaveBeenCalledTimes(1);
        stop();
    });

    it('숨기는 순간 진행 중이던 호출이 끝나도 다음 호출을 예약하지 않는다', async () => {
        let finish!: () => void;
        const callback = vi.fn(() => new Promise<void>(resolve => { finish = resolve; }));
        const stop = startVisiblePolling(callback, 1_000, true);
        await vi.advanceTimersByTimeAsync(0);

        setPageVisibility('hidden');
        finish();
        await vi.advanceTimersByTimeAsync(60_000);

        expect(callback).toHaveBeenCalledTimes(1);
        expect(vi.getTimerCount()).toBe(0);
        stop();
    });

    it('진행 중에 다시 보이면 겹쳐 호출하지 않고, 끝난 뒤 주기로 이어간다', async () => {
        let finish!: () => void;
        const callback = vi.fn(() => new Promise<void>(resolve => { finish = resolve; }));
        const stop = startVisiblePolling(callback, 1_000, true);
        await vi.advanceTimersByTimeAsync(0);

        setPageVisibility('hidden');
        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(0);
        expect(callback).toHaveBeenCalledTimes(1);

        finish();
        await vi.advanceTimersByTimeAsync(1_000);
        expect(callback).toHaveBeenCalledTimes(2);
        stop();
    });

    it('stop 뒤에는 타이머도 가시성 리스너도 남지 않는다', async () => {
        const callback = vi.fn().mockResolvedValue(undefined);
        const stop = startVisiblePolling(callback, 1_000, true);
        await vi.advanceTimersByTimeAsync(0);
        stop();

        expect(vi.getTimerCount()).toBe(0);
        setPageVisibility('hidden');
        setPageVisibility('visible');
        await vi.advanceTimersByTimeAsync(10_000);
        expect(callback).toHaveBeenCalledTimes(1);
    });

    it('간격을 함수로 받으면 매번 새 값으로 예약한다', async () => {
        const callback = vi.fn().mockResolvedValue(undefined);
        let interval = 1_000;
        const stop = startVisiblePolling(callback, () => interval, true);
        await vi.advanceTimersByTimeAsync(0);

        interval = 5_000;
        await vi.advanceTimersByTimeAsync(1_000);
        expect(callback).toHaveBeenCalledTimes(2);
        await vi.advanceTimersByTimeAsync(4_999);
        expect(callback).toHaveBeenCalledTimes(2);
        await vi.advanceTimersByTimeAsync(1);
        expect(callback).toHaveBeenCalledTimes(3);
        stop();
    });
});
