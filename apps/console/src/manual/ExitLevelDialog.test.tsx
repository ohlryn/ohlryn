import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ExitLevelDialog } from './ExitLevelDialog';

describe('ExitLevelDialog share slider', () => {
    it('does not submit zero share and keeps typed amounts synchronized with the slider', async () => {
        const save=vi.fn().mockResolvedValue(null);
        render(<ExitLevelDialog edit={{instrument:'SOL/USDT:USDT',role:'tp',kind:'limit',price:110,full:true,percent:'100',target:{kind:'position',positionId:12}}} quantity={4} precision={2} currency="USDT"
            estimate={(price,fraction)=>({quantity:4*(fraction??1),pnl:(price-100)*4*(fraction??1),side:'long'})} onSave={save} onClose={vi.fn()}/>);
        const slider=screen.getByRole('slider',{name:'Exit percentage'});
        fireEvent.change(slider,{target:{value:'0'}});
        expect(screen.getByRole('button',{name:'Save level'})).toBeDisabled();
        expect(save).not.toHaveBeenCalled();
        fireEvent.change(screen.getByLabelText('Exit size'),{target:{value:'37.5'}});
        expect(screen.getByLabelText('Exit selected share')).toHaveTextContent('37.5%');
        await userEvent.click(screen.getByRole('button',{name:'Save level'}));
        await waitFor(()=>expect(save).toHaveBeenCalledWith({role:'tp',kind:'limit',price:110,size:0.375}));
    });

    it.each([1,33,34,99,100])('previews %i percent and submits it only on Save', async percent => {
        const save=vi.fn().mockResolvedValue(null);
        render(<ExitLevelDialog edit={{instrument:'SOL/USDT:USDT',role:'tp',kind:'limit',price:110,full:false,percent:'',target:{kind:'position',positionId:12}}} quantity={4} precision={2} currency="USDT"
            estimate={(price,fraction)=>({quantity:4*(fraction??1),pnl:(price-100)*4*(fraction??1),side:'long'})} onSave={save} onClose={vi.fn()}/>);
        const slider=screen.getByRole('slider',{name:'Exit percentage'});
        expect(slider).toHaveAttribute('step','1');
        fireEvent.change(slider,{target:{value:String(percent)}});
        expect(screen.getByLabelText('Exit selected share')).toHaveTextContent(`${percent}%`);
        if(percent!==100) expect(screen.getByLabelText('Exit size')).toHaveValue(String(percent));
        expect(screen.getByLabelText('Exit estimated PnL')).toHaveTextContent(`${(40*percent/100).toFixed(2)} USDT`);
        expect(save).not.toHaveBeenCalled();
        await userEvent.click(screen.getByRole('button',{name:'Save level'}));
        await waitFor(()=>expect(save).toHaveBeenCalledExactlyOnceWith({role:'tp',kind:'limit',price:110,...(percent===100?{}:{size:percent/100})}));
    });
});
