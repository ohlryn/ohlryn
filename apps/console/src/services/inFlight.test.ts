import { describe, expect, it, vi } from 'vitest';
import { isAbortError } from '../utils/errors';
import { shareInFlight } from './inFlight';

function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason: unknown) => void;
    const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
}

describe('shareInFlight', () => {
    it('진행 중인 같은 key의 호출은 요청 1회와 같은 응답을 공유한다', async () => {
        const answer = deferred<string>();
        const request = vi.fn(() => answer.promise);

        const first = shareInFlight('k', request);
        const second = shareInFlight('k', request);
        answer.resolve('ok');

        expect(await Promise.all([first, second])).toEqual(['ok', 'ok']);
        expect(request).toHaveBeenCalledTimes(1);
    });

    it('끝난 뒤의 호출은 새 요청이다(응답을 캐시하지 않는다)', async () => {
        const request = vi.fn().mockResolvedValueOnce('a').mockResolvedValueOnce('b');

        expect(await shareInFlight('k', request)).toBe('a');
        expect(await shareInFlight('k', request)).toBe('b');
        expect(request).toHaveBeenCalledTimes(2);
    });

    it('key가 다르면 합치지 않는다', async () => {
        const request = vi.fn().mockResolvedValue('x');

        await Promise.all([shareInFlight('a', request), shareInFlight('b', request)]);

        expect(request).toHaveBeenCalledTimes(2);
    });

    it('실패도 모든 호출자에게 전해지고 다음 호출은 다시 요청한다', async () => {
        const answer = deferred<string>();
        const request = vi.fn().mockReturnValueOnce(answer.promise).mockResolvedValueOnce('again');

        const first = shareInFlight('k', request);
        const second = shareInFlight('k', request);
        answer.reject(new Error('boom'));

        await expect(first).rejects.toThrow('boom');
        await expect(second).rejects.toThrow('boom');
        expect(await shareInFlight('k', request)).toBe('again');
    });

    it('fresh는 진행 중인 요청에 붙지 않고, 이후 호출자는 그 새 요청에 붙는다', async () => {
        const before = deferred<string>();
        const after = deferred<string>();
        const request = vi.fn().mockReturnValueOnce(before.promise).mockReturnValueOnce(after.promise);

        const stale = shareInFlight('k', request);
        const fresh = shareInFlight('k', request, { fresh: true });
        const later = shareInFlight('k', request);
        before.resolve('before');
        after.resolve('after');

        expect(await stale).toBe('before');
        expect(await fresh).toBe('after');
        expect(await later).toBe('after');
        expect(request).toHaveBeenCalledTimes(2);
    });

    it('한 호출자가 abort해도 다른 호출자가 기다리는 동안 요청은 계속된다', async () => {
        const answer = deferred<string>();
        let requestSignal!: AbortSignal;
        const request = vi.fn((signal: AbortSignal) => { requestSignal = signal; return answer.promise; });
        const controller = new AbortController();

        const quitter = shareInFlight('k', request, { signal: controller.signal });
        const stayer = shareInFlight('k', request);
        controller.abort();

        await expect(quitter).rejects.toSatisfy(isAbortError);
        expect(requestSignal.aborted).toBe(false);
        answer.resolve('ok');
        expect(await stayer).toBe('ok');
    });

    it('모든 호출자가 abort하면 요청을 취소하고 다음 호출은 새 요청이다', async () => {
        const answer = deferred<string>();
        let requestSignal!: AbortSignal;
        const request = vi.fn((signal: AbortSignal) => { requestSignal = signal; return answer.promise; })
            .mockName('request');
        const one = new AbortController();
        const two = new AbortController();

        const first = shareInFlight('k', request, { signal: one.signal });
        const second = shareInFlight('k', request, { signal: two.signal });
        one.abort();
        two.abort();

        await expect(first).rejects.toSatisfy(isAbortError);
        await expect(second).rejects.toSatisfy(isAbortError);
        expect(requestSignal.aborted).toBe(true);

        request.mockResolvedValueOnce('new');
        expect(await shareInFlight('k', request)).toBe('new');
        expect(request).toHaveBeenCalledTimes(2);
    });

    it('이미 abort된 signal은 요청하지 않고 거절한다', async () => {
        const request = vi.fn().mockResolvedValue('x');
        const controller = new AbortController();
        controller.abort();

        await expect(shareInFlight('k', request, { signal: controller.signal })).rejects.toSatisfy(isAbortError);
        expect(request).not.toHaveBeenCalled();
    });
});
