import { render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { GridOrderTable } from './GridOrderTable';
import type { GridOrder } from '../types';
import { commandKey } from '../utils/commands';

const order = (id: string): GridOrder => ({
    pair: 'DOGE/USDT:USDT', level: 1, side: 'LONG', price: 0.1, amount: 10, order_id: id,
}) as GridOrder;
const rowOf = (id: string) => within(screen.getByText(id).closest('tr') as HTMLTableRowElement);

describe('GridOrderTable commands', () => {
    it('취소 중인 주문만 Cancelling…으로 비활성이다', () => {
        render(
            <GridOrderTable
                orders={[order('a'), order('b')]}
                onCancelOrder={vi.fn()}
                commands={{ [commandKey.cancelOrder('DOGE/USDT:USDT', 'a')]: { status: 'pending' } }}
            />,
        );

        expect(rowOf('a').getByRole('button', { name: 'Cancelling…' })).toBeDisabled();
        expect(rowOf('b').getByRole('button', { name: 'Cancel' })).toBeEnabled();
    });

    it('Cancel All 진행·실패를 헤더에 보인다', () => {
        const { rerender } = render(
            <GridOrderTable
                orders={[order('a')]}
                onCancelOrder={vi.fn()}
                onCancelAll={vi.fn()}
                commands={{ [commandKey.cancelGridOrders]: { status: 'pending' } }}
            />,
        );
        expect(screen.getByRole('button', { name: 'Cancelling…' })).toBeInTheDocument();

        rerender(
            <GridOrderTable
                orders={[order('a')]}
                onCancelOrder={vi.fn()}
                onCancelAll={vi.fn()}
                commands={{ [commandKey.cancelGridOrders]: { status: 'failed', message: 'Exchange rejected' } }}
            />,
        );
        expect(screen.getByRole('alert')).toHaveTextContent('Exchange rejected');
        expect(screen.getByRole('button', { name: 'Cancel All' })).toBeEnabled();
    });
});
