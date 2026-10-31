import axios, { type InternalAxiosRequestConfig } from 'axios';
import { afterEach, expect, it } from 'vitest';
import { cancelAccountOrder, getAccountOrderPage, invalidateApiCache } from './api';
import type { AccountOrderObservation } from '../types';

const original=axios.defaults.adapter;
const connection={id:'manual-orders-fixture',name:'Mock',url:'http://127.0.0.1:1'};
afterEach(()=>{axios.defaults.adapter=original;invalidateApiCache(connection.id);});

it('uses the console GET route for cursor pages',async()=>{
    let seen:InternalAxiosRequestConfig|undefined;
    axios.defaults.adapter=async config=>{seen=config;return {config,data:{status:'ready',orders:[],next_cursor:null},status:200,statusText:'OK',headers:{}};};
    await getAccountOrderPage(connection,'older');
    expect(seen?.baseURL+seen!.url!).toBe('http://127.0.0.1:1/api/v1/console/manual/account-orders');
    expect(seen?.method).toBe('get');expect(seen?.params).toEqual({limit:100,cursor:'older'});
});

it('sends one exact family and fingerprint through the operator inbox',async()=>{
    const bodies:Record<string,unknown>[]=[];
    axios.defaults.adapter=async config=>{
        const body=JSON.parse(config.data);bodies.push(body);
        return {config,data:{request_id:body.request_id,action:body.action,status:'completed',error:null,result:{outcomes:[]}},status:200,statusText:'OK',headers:{}};
    };
    const order={instrument_id:'BTC/USDT:USDT',venue_order_id:'fixture-tp',client_order_id:'web_fixture',order_family:'algo',cancel_fingerprint:'a'.repeat(64)} as AccountOrderObservation;
    await cancelAccountOrder(connection,order);
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toMatchObject({action:'manual_venue_order_cancel',instrument_id:order.instrument_id,venue_order_id:'fixture-tp',order_family:'algo',cancel_fingerprint:'a'.repeat(64)});
    await expect(cancelAccountOrder(connection,{...order,cancel_fingerprint:undefined})).rejects.toThrow('reviewed order identity');
    expect(bodies).toHaveLength(1);
});
