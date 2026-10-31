import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { AccountOrders } from './AccountOrders';
import type { AccountOrderObservation } from '../types';

const external: AccountOrderObservation = {
    instrument_id:'BTC/USDT:USDT',venue_order_id:'42',client_order_id:'web_42',
    order_family:'ordinary',origin:'venue_external',owner:'manual',order_type:'LIMIT',
    origin_detail:'binance_app_web',
    side:'buy',status:'partially_filled',quantity:1,filled_quantity:.25,price:100,average_price:100,
    updated_at:'2026-10-23T00:00:00Z',collection_path:'rest',parent_order_id:'',
    parent_client_order_id:'',actual_order_id:'',conditional_triggered:false,close_position:false,
    actions:[{request_id:'cancel-1',action:'cancel',via:'manual_tab',at:'2026-10-23T00:01:00Z',status:'uncertain'}],
};

describe('account order provenance',()=>{
    it('shows original external authorship separately from a Manual tab cancellation',async()=>{
        render(<AccountOrders orders={[external]} errors={{}}/>);
        const row=screen.getByRole('row',{name:/BTC\/USDT.*Exchange external/});
        expect(row).toHaveTextContent('0.25');
        await userEvent.click(within(row).getByRole('button',{name:'Details'}));
        const detail=screen.getByRole('region',{name:'Account order details'});
        expect(detail).toHaveTextContent('Exchange external');
        expect(detail).toHaveTextContent('Detected source');
        expect(detail).toHaveTextContent('Binance app (web)');
        expect(detail).toHaveTextContent('web_42');
        expect(detail).toHaveTextContent('Manual tab · cancel · uncertain');
        expect(detail).not.toHaveTextContent('Original source Manual tab');
    });
    it('retains canceled algo history and unknown/system sources with collection errors',async()=>{
        render(<AccountOrders orders={[
            {...external,venue_order_id:'50',order_family:'algo',order_type:'STOP_MARKET',status:'canceled',actual_order_id:'51',parent_order_id:'parent'},
            {...external,venue_order_id:'52',origin:'unknown',owner:'uncertain'},
            {...external,venue_order_id:'53',origin:'venue_system',owner:'venue_system'},
        ]} errors={{'BTC/USDT:USDT':'identity_unresolved'}}/>);
        expect(screen.getByText(/identity unresolved/i)).toBeInTheDocument();
        expect(screen.getByText('Unknown')).toBeInTheDocument();
        expect(screen.getByText('Exchange system')).toBeInTheDocument();
        await userEvent.click(screen.getByRole('button',{name:'All states'}));
        expect(screen.getByRole('row',{name:/STOP_MARKET.*canceled/})).toHaveTextContent('Exchange external');
    });
});
