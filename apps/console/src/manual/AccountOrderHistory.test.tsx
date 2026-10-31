import { StrictMode } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, expect, it, vi } from 'vitest';
import type { AccountOrderObservation } from '../types';
import { AccountOrderHistory } from './AccountOrderHistory';
import type { BotConnection } from '../store/connectionStore';

const page=vi.hoisted(()=>vi.fn());
vi.mock('../services/api',()=>({getAccountOrderPage:page}));
const connection={id:'mock',url:'http://127.0.0.1:1',name:'Mock'} as BotConnection;
const row=(id:string):AccountOrderObservation=>({instrument_id:'BTC/USDT:USDT',venue_order_id:id,client_order_id:'web_'+id,order_family:'ordinary',owner:'manual',origin:'venue_external',order_type:'LIMIT',side:'buy',status:'filled',quantity:1,filled_quantity:1,price:100,average_price:100,updated_at:'2026-10-26T00:00:00Z',collection_path:'rest',parent_order_id:'',parent_client_order_id:'',actual_order_id:'',conditional_triggered:false,close_position:false,actions:[]});
beforeEach(()=>{page.mockReset();});

it('loads past the first page without duplicating an identity',async()=>{
    page.mockResolvedValueOnce({status:'ready',orders:[row('1')],next_cursor:'older'}).mockResolvedValueOnce({status:'ready',orders:[row('1'),row('2')],next_cursor:null});
    render(<AccountOrderHistory connection={connection} latest={[]}/>);
    await userEvent.click(await screen.findByRole('button',{name:'Load older orders'}));
    expect(await screen.findByText('All recorded orders loaded')).toBeInTheDocument();
    expect(screen.getByText('2 loaded')).toBeInTheDocument();
    expect(screen.getAllByRole('row')).toHaveLength(3);
});

it('shows a retryable history error without hiding existing evidence',async()=>{
    page.mockRejectedValueOnce(new Error('History offline')).mockResolvedValueOnce({status:'ready',orders:[row('3')],next_cursor:null});
    render(<AccountOrderHistory connection={connection} latest={[]}/>);
    expect(await screen.findByRole('alert')).toHaveTextContent('History offline');
    await userEvent.click(screen.getByRole('button',{name:'Retry history'}));
    expect(await screen.findByText('1 loaded')).toBeInTheDocument();
});

it('still loads under StrictMode after its first effect is aborted',async()=>{
    page.mockImplementation((_connection, _cursor, signal:AbortSignal)=>new Promise(resolve=>setTimeout(()=>{if(!signal.aborted)resolve({status:'ready',orders:[row('4')],next_cursor:null});},0)));
    render(<StrictMode><AccountOrderHistory connection={connection} latest={[]}/></StrictMode>);
    expect(await screen.findByText('1 loaded')).toBeInTheDocument();
});
