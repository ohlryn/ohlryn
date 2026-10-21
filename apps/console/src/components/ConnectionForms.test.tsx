import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AddConnectionModal } from '../pages/Dashboard';
import { ConnectionManager } from './ConnectionManager';

const api = vi.hoisted(() => ({ getBots: vi.fn(), invalidateApiCache: vi.fn() }));
const store = vi.hoisted(() => ({ connections: [], addConnection: vi.fn(), removeConnection: vi.fn(), updateConnection: vi.fn() }));
vi.mock('../services/api', () => api);
vi.mock('../store/connectionStore', () => ({ useConnectionStore: () => store }));
vi.mock('../store/botStore', () => ({ useBotStore: vi.fn() }));
vi.mock('../store/botPreferencesStore', () => ({ useBotPreferencesStore: () => ({ connectionOrder: [], setConnectionOrder: vi.fn() }) }));

describe.each(['dashboard', 'manager'])('%s connection form', surface => {
    const close = vi.fn();
    beforeEach(() => { vi.clearAllMocks(); api.getBots.mockResolvedValue({ bots: [] }); });
    const open = async () => {
        render(surface === 'dashboard' ? <AddConnectionModal onClose={close} /> : <ConnectionManager onClose={close} />);
        if (surface === 'manager') await userEvent.click(screen.getByRole('button', { name: 'Add Connection' }));
        return screen.getByPlaceholderText('Bot Server 1');
    };
    it('Enter는 기존 검증 후 연결을 한 번 저장한다', async () => {
        const name = await open(); await userEvent.type(name, 'Mock server');
        await userEvent.keyboard('{Enter}');
        await waitFor(() => expect(store.addConnection).toHaveBeenCalledOnce());
        expect(api.getBots).toHaveBeenCalledOnce();
        expect(store.addConnection).toHaveBeenCalledWith(expect.objectContaining({ name: 'Mock server' }));
        if (surface === 'dashboard') expect(close).toHaveBeenCalledOnce();
        else expect(screen.queryByPlaceholderText('Bot Server 1')).not.toBeInTheDocument();
    });
    it('필수값 누락이나 연결 실패는 입력을 유지하며 저장하지 않는다', async () => {
        const name = await open(); name.focus(); await userEvent.keyboard('{Enter}');
        expect(screen.getByText('Name and URL are required.')).toBeInTheDocument();
        expect(api.getBots).not.toHaveBeenCalled();
        api.getBots.mockRejectedValueOnce(new Error('mock offline'));
        await userEvent.type(name, 'Keep this'); await userEvent.keyboard('{Enter}');
        expect(await screen.findByText(/Connection failed: mock offline/)).toBeInTheDocument();
        expect(name).toHaveValue('Keep this'); expect(store.addConnection).not.toHaveBeenCalled();
    });
    it('검증 중 중복 submit은 저장을 복제하지 않는다', async () => {
        let finish!: (value: unknown) => void;
        api.getBots.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
        const name = await open(); await userEvent.type(name, 'Once'); await userEvent.keyboard('{Enter}');
        const form = screen.getByRole('form', { name: 'Add connection' });
        fireEvent.submit(form); fireEvent.submit(form);
        expect(api.getBots).toHaveBeenCalledOnce();
        await act(async () => finish({ bots: [] }));
        expect(store.addConnection).toHaveBeenCalledOnce();
    });
    it('IME 조합 확정 Enter는 막고 Cancel은 submit하지 않는다', async () => {
        const name = await open(); await userEvent.type(name, 'Server');
        expect(fireEvent.keyDown(name, { key: 'Enter', isComposing: true, keyCode: 229 })).toBe(false);
        expect(api.getBots).not.toHaveBeenCalled();
        await userEvent.click(screen.getByRole('button', { name: 'Cancel' }));
        expect(store.addConnection).not.toHaveBeenCalled();
    });
});
