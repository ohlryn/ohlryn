import type { AxiosInstance } from 'axios';

export interface ManualCashFlowEventInput {
    kind: 'deposit' | 'withdrawal';
    amount: number;
    asset: string;
    event_time: string;
}

export interface OperatorCommand {
    action: 'start' | 'stop' | 'manual_entry' | 'manual_add' | 'manual_reduce' | 'close_position'
        | 'cancel_order' | 'cancel_all_orders' | 'cancel_grid_orders' | 'close_all_positions'
        | 'manual_cash_flow_add' | 'manual_cash_flow_edit' | 'manual_cash_flow_delete'
        | 'adopt_residual' | 'release_manual' | 'manual_exit_set' | 'manual_exit_remove' | 'manual_venue_exit_cancel' | 'manual_venue_order_cancel' | 'manual_watch'
        | 'block_entries' | 'lift_entry_block' | 'resume_portfolio';
    instrument_id?: string;
    strategy_id?: string;
    client_order_id?: string;
    venue_order_id?: string;
    order_family?: string;
    cancel_fingerprint?: string;
    side?: 'long' | 'short';
    stake_amount?: number;
    leverage?: number;
    amount?: number;
    observed_from?: string;
    observed_to?: string;
    flows?: ManualCashFlowEventInput[];
    note?: string;
    window_id?: number;
    order_type?: 'market' | 'limit';
    price?: number;
    exits?: { role: 'tp' | 'sl'; kind: 'limit' | 'market'; price: number; size?: number }[];
    exit_id?: string;
    role?: 'tp' | 'sl';
    kind?: 'limit' | 'market';
    size?: number;
    watch?: boolean;
    scope?: 'bot' | 'instrument' | 'strategy';
    target?: string;
    starts_at?: string;
    ends_at?: string;
    duration_seconds?: number;
    cancel_pending?: boolean;
    include_operator?: boolean;
    reason?: string;
    block_id?: number;
}

export interface OperatorReceipt {
    request_id: string;
    action: OperatorCommand['action'];
    status: 'queued' | 'executing' | 'completed' | 'rejected' | 'uncertain';
    error: { code: string; message: string } | null;
    result: {
        paused?: boolean;
        outcomes: { status: string; error?: { code: string; message: string } | null }[];
        resolution?: { retry_allowed: boolean; resolving_request_id: string; resolved_at: string; kind: string };
    } | null;
}

type Target = { id: string; url: string; username?: string };
const active = new Map<string, Promise<OperatorReceipt>>();

/** Keep a pending action's identity across response loss and page reloads. No credentials are stored. */
export function sendOperatorCommand(api: AxiosInstance, target: Target, command: OperatorCommand): Promise<OperatorReceipt> {
    const canonical = Object.fromEntries(Object.entries(command).filter(([, value]) => value !== undefined && value !== null).sort(([a], [b]) => a.localeCompare(b)));
    const key = 'ohlryn-command:' + JSON.stringify([target.id, target.url, target.username, canonical]);
    const running = active.get(key);
    if (running) return running;
    const operation = execute(api, command, key).finally(() => active.delete(key));
    active.set(key, operation);
    return operation;
}

async function execute(api: AxiosInstance, command: OperatorCommand, key: string): Promise<OperatorReceipt> {
    let requestId = sessionStorage.getItem(key);
    if (!requestId) {
        requestId = crypto.randomUUID();
        // Persist before transmitting. If storage is unavailable, do not send a non-recoverable action.
        sessionStorage.setItem(key, requestId);
    }
    let response = await api.post('/commands', { ...command, request_id: requestId });
    const deadline = Date.now() + 60_000;
    while (true) {
        const receipt = response.data as OperatorReceipt;
        if (!receipt || receipt.request_id !== requestId || receipt.action !== command.action
            || !['queued', 'executing', 'completed', 'rejected', 'uncertain'].includes(receipt.status)) {
            throw new Error('Invalid command receipt. The request identity was retained for recovery.');
        }
        if (receipt.status === 'uncertain') {
            const resolution = receipt.result?.resolution;
            if (command.action === 'manual_entry' && resolution?.retry_allowed === true
                && resolution.kind === 'leverage_binding_confirmed_no_order_submission'
                && typeof resolution.resolving_request_id === 'string' && resolution.resolving_request_id.length > 0
                && typeof resolution.resolved_at === 'string' && Number.isFinite(Date.parse(resolution.resolved_at))) {
                sessionStorage.removeItem(key);
                throw new Error('Leverage recovery is confirmed. No order was submitted. Submit again to place a new order.');
            }
            const reason = (receipt.result as { reason?: unknown } | null)?.reason;
            throw new Error(`Command ${requestId} outcome is uncertain. Check orders before issuing another action.`
                + (typeof reason === 'string' ? ` (${reason})` : ''));
        }
        if (receipt.status === 'rejected') {
            sessionStorage.removeItem(key);
            // The code says which refusal it was; the message alone is often generic.
            const message = receipt.error?.message || 'Command was rejected by the trading runtime.';
            throw new Error(receipt.error?.code ? `${message} (${receipt.error.code})` : message);
        }
        if (receipt.status === 'completed') {
            if (!receipt.result || !Array.isArray(receipt.result.outcomes)
                || (command.action === 'stop' && receipt.result.paused !== true)
                || (command.action === 'start' && receipt.result.paused !== false)) {
                throw new Error('Invalid command result. The request identity was retained for recovery.');
            }
            const failures = receipt.result?.outcomes?.filter(outcome => ['rejected', 'uncertain'].includes(outcome.status)) ?? [];
            if (failures.length) {
                const code = failures.find(outcome => outcome.error?.code)?.error?.code;
                throw new Error('Some commands did not complete. Check the command result before retrying.'
                    + (code ? ` (${code})` : ''));
            }
            sessionStorage.removeItem(key);
            return receipt;
        }
        if (Date.now() >= deadline) {
            throw new Error('Command is still pending. Retrying will check the same request, without submitting it twice.');
        }
        await new Promise(resolve => setTimeout(resolve, 750));
        response = await api.get(`/commands/${encodeURIComponent(requestId)}`);
    }
}
