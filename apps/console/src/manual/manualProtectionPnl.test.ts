import { expect, it } from 'vitest';
import type { ManualExitLevel, ManualHolding } from '../types';
import { holdingExitPnl } from './model';

const holding={side:'long',average_price:100,amount:2,leverage:10,pnl_model:'linear',contract_multiplier:0.5,settlement_currency:'USDT'} as ManualHolding;
const level={price:120,quantity:0.4,source:'venue',role:'tp'} as ManualExitLevel;

it('uses the partial contract quantity and multiplier, without multiplying by leverage',()=>{
    expect(holdingExitPnl(holding,level)).toBe(4);
    expect(holdingExitPnl({...holding,side:'short'},{...level,price:80})).toBe(4);
    expect(holdingExitPnl({...holding,side:'short'},level)).toBe(-4);
});
it('does not invent an estimate for inverse, unknown, oversized or account-full orders',()=>{
    expect(holdingExitPnl({...holding,pnl_model:'inverse'},level)).toBeNull();
    expect(holdingExitPnl({...holding,pnl_model:undefined},level)).toBeNull();
    expect(holdingExitPnl(holding,{...level,quantity:3})).toBeNull();
    expect(holdingExitPnl(holding,{...level,quantity:null})).toBeNull();
    expect(holdingExitPnl({...holding,settlement_currency:null},level)).toBeNull();
});
