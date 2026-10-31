import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import { CancelOrderDialog, type CancelReview } from './CancelOrderDialog';

const target = (confirm: CancelReview['confirm']): CancelReview => ({key:'tp-2',instrument:'BTC/USDT:USDT',type:'TP market',side:'sell',quantity:0.25,price:120,identity:'algo #tp-2',label:'Cancel TP',confirm});

it('reviews the exact selected TP, and Back sends nothing', async () => {
    const confirm=vi.fn().mockResolvedValue(null), close=vi.fn();
    render(<CancelOrderDialog target={target(confirm)} onClose={close}/>);
    expect(confirm).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toHaveTextContent('BTC/USDT:USDT');
    expect(screen.getByRole('dialog')).toHaveTextContent('SELL');
    expect(screen.getByRole('dialog')).toHaveTextContent('0.25');
    expect(screen.getByRole('dialog')).toHaveTextContent('120.00000000');
    expect(screen.getByRole('dialog')).toHaveTextContent('algo #tp-2');
    await userEvent.click(screen.getByRole('button',{name:'Back'}));
    expect(close).toHaveBeenCalledOnce();expect(confirm).not.toHaveBeenCalled();
});

it('locks repeated clicks until the selected cancel is confirmed', async () => {
    let finish!: (result:null)=>void;
    const confirm=vi.fn(()=>new Promise<null>(resolve=>{finish=resolve;})), close=vi.fn();
    render(<CancelOrderDialog target={target(confirm)} onClose={close}/>);
    await userEvent.dblClick(screen.getByRole('button',{name:'Cancel TP'}));
    expect(confirm).toHaveBeenCalledOnce();
    expect(screen.getByRole('button',{name:'Cancelling…'})).toBeDisabled();
    expect(screen.getByRole('button',{name:'Back'})).toBeDisabled();
    await act(async()=>finish(null));
    expect(close).toHaveBeenCalledOnce();
});

it('keeps an error visible without automatically retrying', async () => {
    const confirm=vi.fn().mockResolvedValue('Order changed. Review again.'), close=vi.fn();
    render(<CancelOrderDialog target={target(confirm)} onClose={close}/>);
    await userEvent.click(screen.getByRole('button',{name:'Cancel TP'}));
    expect(await screen.findByRole('alert')).toHaveTextContent('Order changed');
    expect(confirm).toHaveBeenCalledOnce();expect(close).not.toHaveBeenCalled();
});
