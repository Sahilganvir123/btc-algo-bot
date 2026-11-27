"""Demo-first Delta Exchange options seller. Live execution requires explicit opt-in."""
import hashlib, hmac, os, threading, time, math
import json, uuid
from datetime import datetime
from urllib.parse import urlencode
import pandas as pd
import pytz, requests
from pathlib import Path
from dotenv import dotenv_values, load_dotenv
import database as db

ENV_FILE=Path(__file__).with_name('.env')
ENV_SETTINGS=dotenv_values(ENV_FILE)
load_dotenv(ENV_FILE)
USD_INR_RATE=float(ENV_SETTINGS.get('USD_INR_RATE') or os.getenv('USD_INR_RATE') or 85)
IST = pytz.timezone('Asia/Kolkata')
BASE = (ENV_SETTINGS.get('DELTA_BASE_URL') or os.getenv('DELTA_BASE_URL') or 'https://cdn-ind.testnet.deltaex.org').rstrip('/')
API_KEY = os.getenv('DELTA_API_KEY') or ENV_SETTINGS.get('DELTA_API_KEY') or ''
API_SECRET = os.getenv('DELTA_API_SECRET') or ENV_SETTINGS.get('DELTA_API_SECRET') or ''
LIVE = str(ENV_SETTINGS.get('LIVE_TRADING_ENABLED') or os.getenv('LIVE_TRADING_ENABLED') or 'false').lower() == 'true'
ORDERS_ENABLED = str(ENV_SETTINGS.get('ORDER_EXECUTION_ENABLED') or os.getenv('ORDER_EXECUTION_ENABLED') or 'false').lower() == 'true'
TIMEFRAMES = {'1m':'1m','15m':'15m','30m':'30m','1h':'1h'}

class Delta:
    def request(self, method, path, params=None, payload=None, private=False):
        query = ('?' + urlencode(params, doseq=True)) if params else ''
        body = '' if payload is None else __import__('json').dumps(payload,separators=(',',':'))
        headers={'Accept':'application/json','Content-Type':'application/json','User-Agent':'python-delta-bot'}
        if private:
            if not API_KEY or not API_SECRET: raise RuntimeError('Delta API credentials are not configured')
            ts=str(int(time.time())); signature=hmac.new(API_SECRET.encode(),(method.upper()+ts+path+query+body).encode(),hashlib.sha256).hexdigest()
            headers.update({'api-key':API_KEY,'timestamp':ts,'signature':signature})
        response=requests.request(method,BASE+path+query,data=body or None,headers=headers,timeout=10)
        try:
            data=response.json()
        except ValueError:
            data={}
        if not response.ok or data.get('success') is False:
            detail=data.get('error') or response.text[:500] or response.reason
            if isinstance(detail,dict):
                detail={key:detail.get(key) for key in ('code','message','context') if detail.get(key) is not None}
            raise RuntimeError(f"Delta API {response.status_code}: {detail}")
        return data.get('result',data)

    def get(self,path,params=None,private=False): return self.request('GET',path,params,private=private)
    def post(self,path,payload): return self.request('POST',path,payload=payload,private=True)
    def delete(self,path,payload=None): return self.request('DELETE',path,payload=payload,private=True)

class TradingBot:
    def __init__(self):
        self.api=Delta(); self.stop_event=threading.Event(); self.lock=threading.RLock()
        self.state={'trend':None,'supertrend':None,'spot':None,'position':None,'wallet_usd':None,'last_error':None,'running':False,'recovery_required':False}
        self.active_trade_id=None; self.active_product=None; self.active_sl=None; self.active_qty=0; self.stage='INITIAL_600_SL'; self.test_trade_active=False; self.best_favorable_price=None
        self.last_signal_candle=None; self.last_wallet_sample=0
        self.telegram_offset=0; self.started=False
        self._last_exchange_position={}

    def log(self,level,msg):
        db.log(level,msg)
        self.state['last_log']=msg

    def call(self, fn, *args, **kwargs):
        try: return fn(*args,**kwargs)
        except Exception as e:
            self.state['last_error']=str(e); self.log('ERROR',e); return None

    def apply_wallet_balances(self, wallet):
        rows=wallet if isinstance(wallet,list) else wallet.get('results',wallet.get('balances',[]))
        candidates=[row for row in rows if str(row.get('asset_symbol','')).upper() in ('USD','USDC','USDT')]
        if not candidates: raise RuntimeError('Delta returned no USD/USDC/USDT wallet row')
        row=next((item for item in candidates if str(item.get('asset_symbol','')).upper()=='USD'),candidates[0])
        total=float(row.get('balance') or row.get('available_balance') or 0)
        available=float(row.get('available_balance') or 0)
        self.state.update({'wallet_usd':total,'wallet_available_usd':available,'wallet_asset':str(row.get('asset_symbol','USD')).upper(),'wallet_error':None})
        with db.connect() as con: con.execute('INSERT INTO wallet_snapshots(balance_usd) VALUES(?)',(total,))
        return {'asset':self.state['wallet_asset'],'balance':total,'available':available}

    def refresh_wallet(self, force=False):
        if not force and time.time()-self.last_wallet_sample<=60: return
        self.last_wallet_sample=time.time()
        try:
            wallet=self.api.get('/v2/wallet/balances',private=True)
            self.apply_wallet_balances(wallet)
        except Exception as exc:
            self.state['wallet_error']=str(exc)
            self.log('WARN',f'Wallet refresh failed: {exc}')

    def candles(self, timeframe):
        # Delta candle timestamps are requested in Unix seconds.
        resolution=TIMEFRAMES[timeframe]
        end=int(time.time())
        lookback=60*1800 if timeframe=='1m' else 86400*5
        result=self.api.get('/v2/history/candles',{'symbol':'BTCUSD','resolution':resolution,'start':end-lookback,'end':end})
        rows=result if isinstance(result,list) else result.get('candles',[])
        frame=pd.DataFrame(rows)
        if frame.empty: return frame
        aliases={'time':'timestamp','t':'timestamp','o':'open','h':'high','l':'low','c':'close'}
        frame=frame.rename(columns={k:v for k,v in aliases.items() if k in frame.columns})
        for c in ('open','high','low','close'): frame[c]=pd.to_numeric(frame[c])
        return frame.sort_values('timestamp').reset_index(drop=True)

    @staticmethod
    def supertrend(frame,length,multiplier):
        if len(frame)<length+2: return None,None
        high,low,close=frame.high,frame.low,frame.close
        tr=pd.concat([high-low,(high-close.shift()).abs(),(low-close.shift()).abs()],axis=1).max(axis=1)
        atr=tr.ewm(alpha=1/length,adjust=False,min_periods=length).mean()
        mid=(high+low)/2; upper=mid+multiplier*atr; lower=mid-multiplier*atr
        final_u,final_l=upper.copy(),lower.copy(); trend=[True]*len(frame)
        valid_atr=[i for i,value in enumerate(atr.to_numpy()) if pd.notna(value)]
        if not valid_atr: return None,None
        for i in range(valid_atr[0]+1,len(frame)):
            final_u.iloc[i]=upper.iloc[i] if upper.iloc[i]<final_u.iloc[i-1] or close.iloc[i-1]>final_u.iloc[i-1] else final_u.iloc[i-1]
            final_l.iloc[i]=lower.iloc[i] if lower.iloc[i]>final_l.iloc[i-1] or close.iloc[i-1]<final_l.iloc[i-1] else final_l.iloc[i-1]
            trend[i]= (close.iloc[i]>final_u.iloc[i-1]) if not trend[i-1] else not (close.iloc[i]<final_l.iloc[i-1])
        line=final_l if trend[-1] else final_u
        return ('BULLISH' if trend[-1] else 'BEARISH'),float(line.iloc[-1])

    def weekend_allowed(self,now=None):
        now=now or datetime.now(IST)
        if now.weekday() >= 5: return False
        if now.weekday()==4 and (now.hour,now.minute)>=(23,30): return False
        return True

    def products(self):
        result=self.api.get('/v2/products')
        return result if isinstance(result,list) else result.get('products',[])

    def choose_option(self,option_type,spot):
        now=datetime.now(IST).date()
        eligible=[]
        for p in self.products():
            exp=p.get('expiry_date') or p.get('settlement_time'); typ=str(p.get('option_type') or p.get('contract_type','')).upper()
            expected=('PUT','PUT_OPTIONS') if option_type=='PUT' else ('CALL','CALL_OPTIONS')
            identity=' '.join(str(p.get(k,'')) for k in ('symbol','underlying_asset','underlying_asset_symbol')).upper()
            if 'BTC' not in identity or not exp or typ not in expected: continue
            if p.get('state') not in (None,'live') or p.get('trading_status') not in (None,'operational'): continue
            try: expiry=datetime.fromisoformat(str(exp)[:10]).date()
            except ValueError: continue
            days=(expiry-now).days
            strike=float(p.get('strike_price') or 0)
            if 7<=days<=14 and strike>0: eligible.append((abs(days-10),abs(strike-spot),p,expiry))
        if not eligible: raise RuntimeError('No option expiry in the required 7â€“14 day range')
        _,_,product,expiry=min(eligible,key=lambda x:(x[0],x[1]))
        return product,expiry.isoformat()

    def best_bid(self,symbol):
        data=self.api.get('/v2/l2orderbook/'+symbol,{'depth':1})
        bids=data.get('buy',data.get('bids',[]))
        if not bids: raise RuntimeError('Order book has no bid')
        return float(bids[0].get('price') if isinstance(bids[0],dict) else bids[0][0])

    def stop_limit_price(self,product,trigger_price):
        """Return a buy-stop limit with a small execution buffer above its trigger."""
        tick=float(product.get('tick_size') or 0.5)
        buffer=max(tick,abs(float(trigger_price))*0.02)
        return round(math.ceil((float(trigger_price)+buffer)/tick)*tick,8)
    def order(self,product,side,size,kind='market',price=None,reduce_only=False,stop_price=None,client_order_id=None,emergency=False,bracket_stop_loss_price=None,bracket_take_profit_price=None):
        payload={'product_id':product['id'],'size':int(size),'side':side,'order_type':kind+'_order'}
        if price is not None: payload['limit_price']=str(price)
        if reduce_only: payload['reduce_only']=True
        if stop_price is not None: payload.update({'stop_order_type':'stop_loss_order','stop_price':str(stop_price),'stop_trigger_method':'mark_price'})
        if bracket_stop_loss_price is not None and bracket_take_profit_price is not None: payload.update({'bracket_stop_loss_price':str(bracket_stop_loss_price),'bracket_take_profit_price':str(bracket_take_profit_price),'bracket_stop_trigger_method':'mark_price'})
        if client_order_id: payload['client_order_id']=client_order_id[:32]
        if kind=='limit': payload['time_in_force']='gtc'
        if not ORDERS_ENABLED and not (emergency and reduce_only): raise RuntimeError('Order execution disabled; set ORDER_EXECUTION_ENABLED=true only after reviewing configuration')
        if 'testnet' not in BASE.lower() and not LIVE: raise RuntimeError('Production orders blocked; set LIVE_TRADING_ENABLED=true explicitly')
        return self.api.post('/v2/orders',payload)

    def enter_short(self,trend,spot,settings):
        product,expiry=self.choose_option('PUT' if trend=='BULLISH' else 'CALL',spot)
        qty=int(settings['lot_size'])
        bid=self.best_bid(product['symbol'])
        client_id='bot-e-'+uuid.uuid4().hex[:20]
        existing=self.api.get('/v2/positions',{'product_id':str(product['id'])},private=True)
        if abs(float(existing.get('size',0)))>0:
            self.state['recovery_required']=True; db.update_settings(algo_enabled=0)
            raise RuntimeError(f"Refusing entry: {product['symbol']} already has an exchange position")
        try:
            placed=self.order(product,'sell',qty,'limit',bid,client_order_id=client_id)
        except Exception:
            self.state['recovery_required']=True; db.update_settings(algo_enabled=0)
            self.log('CRITICAL',f'Entry request status is uncertain for {client_id}; algo disabled pending exchange reconciliation')
            raise
        order_id=placed.get('id')
        if not order_id: raise RuntimeError('Delta did not return an entry order id')
        time.sleep(3)
        order_state=self.api.get(f'/v2/orders/{order_id}',private=True)
        if isinstance(order_state,dict) and 'order' in order_state: order_state=order_state['order']
        state=str(order_state.get('state','')).lower()
        unfilled=int(order_state.get('unfilled_size',qty))
        if state not in ('closed','filled') and unfilled>0:
            self.api.delete('/v2/orders',{'id':order_id,'product_id':product['id']})
            order_state=self.api.get(f'/v2/orders/{order_id}',private=True)
            if isinstance(order_state,dict) and 'order' in order_state: order_state=order_state['order']
            unfilled=int(order_state.get('unfilled_size',unfilled))
        first_filled=max(0,qty-unfilled)
        first_avg=float(order_state.get('average_fill_price') or bid)
        order_ids=[str(order_id)]
        market_filled=0; market_avg=bid
        if unfilled>0:
            placed=self.order(product,'sell',unfilled,'market',client_order_id='bot-m-'+uuid.uuid4().hex[:20])
            if placed.get('id'): order_ids.append(str(placed['id']))
            market_avg=float(placed.get('average_fill_price') or bid)
            market_filled=max(0,int(placed.get('size',unfilled))-int(placed.get('unfilled_size',0)))
        filled_qty=first_filled+market_filled
        if filled_qty<=0: raise RuntimeError('Entry order was not filled; no position opened')
        entry=(first_avg*first_filled+market_avg*market_filled)/filled_qty
        if filled_qty<qty:
            db.update_settings(algo_enabled=0)
            self.log('CRITICAL',f'Only {filled_qty}/{qty} contracts filled; disabling new entries and protecting the filled quantity')
        self.active_trade_id=db.open_trade(product['symbol'],expiry,'PUT' if trend=='BULLISH' else 'CALL',settings['lot_size'],entry,product['id'],filled_qty,order_id)
        self.active_product=product; self.active_qty=filled_qty; self.active_sl=entry+600; self.stage='INITIAL_600_SL'; self.best_favorable_price=entry
        for oid in order_ids[1:]: db.add_trade_order(self.active_trade_id,oid)
        self.state['position']={'symbol':product['symbol'],'expiry':expiry,'option_type':'PUT' if trend=='BULLISH' else 'CALL','lot_size':filled_qty,'entry':entry,'sl':self.active_sl,'stage':self.stage}
        try:
            stop=self.order(product,'buy',filled_qty,'limit',price=self.stop_limit_price(product,self.active_sl),reduce_only=True,stop_price=self.active_sl,client_order_id='bot-s-'+uuid.uuid4().hex[:20])
            db.set_trade_stop(self.active_trade_id,stop.get('id'),self.active_sl,self.stage)
        except Exception:
            self.log('CRITICAL','Initial protective stop failed; attempting immediate reduce-only market close')
            try: self.square_off('INITIAL_600_SL')
            except Exception:
                self.state['recovery_required']=True
                db.update_settings(algo_enabled=0)
                self.log('CRITICAL','Emergency close did not confirm. Algo disabled; inspect the Delta position immediately.')
            raise
        self.log('INFO',f"Opened {product['symbol']} short ({filled_qty} contracts) at {entry}")

    def cancel_stops(self):
        if not self.active_product: return
        orders=self.api.get('/v2/orders',{'product_ids':str(self.active_product['id']),'states':'open,pending'},private=True)
        rows=orders if isinstance(orders,list) else orders.get('orders',[])
        for o in rows:
            if o.get('stop_order_type') and str(o.get('client_order_id','')).startswith('bot-s-'):
                self.api.delete('/v2/orders',{'id':o['id'],'product_id':self.active_product['id']})

    def realized_pnl_usd(self, exit_order_id=None):
        trade=db.get_open_trade()
        if not trade: return None
        ids=set(json.loads(trade.get('order_ids') or '[]'))
        if exit_order_id: ids.add(str(exit_order_id))
        fills=self.api.get('/v2/fills',{'product_ids':str(trade['product_id']),'start_time':int(trade['opened_epoch'] or 0)*1_000_000,'page_size':100},private=True)
        rows=fills if isinstance(fills,list) else fills.get('fills',[])
        selected=[f for f in rows if str(f.get('order_id')) in ids and f.get('fill_type')=='normal']
        if not selected: return None
        selected.sort(key=lambda f:str(f.get('created_at','')))
        total_fees=0.0; last_realized=None; settle_asset=''; realized_spot=0.0
        for fill in selected:
            settle=str(fill.get('settling_asset_symbol','')).upper()
            meta=fill.get('meta_data') or {}
            spot=float(meta.get('spot') or 0)
            total_fees+=float(fill.get('commission') or 0)
            pos=meta.get('new_position') or {}
            realized=fill.get('realized_pnl',pos.get('realized_pnl'))
            if realized is not None:
                last_realized=float(realized); settle_asset=settle; realized_spot=spot
        if last_realized is None: return None
        if settle_asset in ('USD','USDC','USDT'): rate=1.0
        elif settle_asset=='BTC':
            rate=realized_spot
            if not rate:
                ticker=self.api.get('/v2/tickers/BTCUSD')
                rate=float(ticker.get('spot_price') or ticker.get('close') or 0)
            if not rate: return None
        else: return None
        return last_realized*rate-total_fees*rate

    def filled_order_price(self, order_id):
        if not order_id: return None
        trade=db.get_open_trade()
        if not trade: return None
        fills=self.api.get('/v2/fills',{'product_ids':str(trade['product_id']),'start_time':int(trade['opened_epoch'] or 0)*1_000_000,'page_size':100},private=True)
        rows=fills if isinstance(fills,list) else fills.get('fills',[])
        rows=[f for f in rows if str(f.get('order_id'))==str(order_id) and f.get('fill_type')=='normal']
        total_size=sum(float(f.get('size') or 0) for f in rows)
        if not total_size: return None
        return sum(float(f['price'])*float(f.get('size') or 0) for f in rows)/total_size

    def square_off(self,stage='ST_FLIP_EXIT',emergency=False):
        if not self.active_product: return
        if stage=='UNPROTECTED_RECOVERY':
            trade=db.get_open_trade()
            if trade and trade.get('pending_exit_stage'): stage=trade['pending_exit_stage']
        self.cancel_stops()
        try:
            exit_order=self.order(self.active_product,'buy',self.active_qty,'market',reduce_only=True,client_order_id='bot-x-'+uuid.uuid4().hex[:20],emergency=emergency)
        except Exception:
            self.state['recovery_required']=True; db.update_settings(algo_enabled=0)
            self.log('CRITICAL','Market close result is uncertain; algo disabled until position reconciliation')
            raise
        db.set_exit_order(self.active_trade_id,exit_order.get('id'),stage)
        # Verify no open position before classifying the close or allowing a new entry.
        deadline=time.time()+10
        while time.time()<deadline:
            result=self.api.get('/v2/positions',{'product_id':str(self.active_product['id'])},private=True)
            position=result if isinstance(result,dict) else {}
            if abs(float(position.get('size',0)))==0:
                price=float(exit_order.get('average_fill_price') or self.filled_order_price(exit_order.get('id')) or self.active_sl or 0)
                pnl=self.realized_pnl_usd(exit_order.get('id'))
                db.add_trade_order(self.active_trade_id,exit_order.get('id'))
                db.close_trade(self.active_trade_id,price,stage,pnl)
                self.active_product=None; self.active_trade_id=None; self.active_qty=0; self.test_trade_active=False; self.best_favorable_price=None; self.state['position']=None
                self.state['recovery_required']=False
                self.log('INFO',f'Position closed: {stage}'); return
            time.sleep(1)
        self.state['recovery_required']=True; db.update_settings(algo_enabled=0)
        raise RuntimeError('Position close not confirmed; blocking new entries')

    def check_exchange_position(self):
        if not self.active_product: return False
        current=self.api.get('/v2/positions',{'product_id':str(self.active_product['id'])},private=True)
        self._last_exchange_position=current
        if abs(float(current.get('size',0)))>0: return False
        trade=db.get_open_trade()
        exit_price=self.active_sl or self.state['position']['entry']
        stage='MANUAL_EXCHANGE_CLOSE'
        exit_id=None
        if trade and trade.get('stop_order_id'):
            order=self.api.get(f"/v2/orders/{trade['stop_order_id']}",private=True)
            if isinstance(order,dict) and 'order' in order: order=order['order']
            if order.get('state')=='closed':
                exit_price=float(order.get('average_fill_price') or self.filled_order_price(order.get('id')) or exit_price)
                stage=trade.get('stage') or self.stage
                exit_id=order.get('id')
        if not exit_id and trade and trade.get('exit_order_id'):
            order=self.api.get(f"/v2/orders/{trade['exit_order_id']}",private=True)
            if isinstance(order,dict) and 'order' in order: order=order['order']
            if order.get('state')=='closed':
                exit_price=float(order.get('average_fill_price') or self.filled_order_price(order.get('id')) or exit_price)
                stage=trade.get('pending_exit_stage') or 'MANUAL_EXCHANGE_CLOSE'
                exit_id=order.get('id')
        pnl=self.realized_pnl_usd(exit_id) if exit_id else None
        db.close_trade(self.active_trade_id,exit_price,stage,pnl)
        self.log('INFO',f'Exchange position closed: {stage}')
        self.active_product=None; self.active_trade_id=None; self.active_qty=0; self.test_trade_active=False; self.best_favorable_price=None
        self.state['position']=None
        return True

    def update_unrealized(self, exchange_position):
        pos=self.state.get('position')
        if not pos: return
        pnl=float(exchange_position.get('unrealized_pnl') or 0)
        settling=self.active_product.get('settling_asset') or {}
        asset=str(settling.get('symbol') if isinstance(settling,dict) else settling).upper()
        if asset=='BTC': pnl*=float(self.state.get('spot') or 0)
        elif asset not in ('USD','USDC','USDT'): pnl=None
        rate=USD_INR_RATE
        pos.update({'pnl_usd':pnl,'pnl_inr':pnl*rate if pnl is not None else None})

    def trail(self,ltp):
        pos=self.state.get('position')
        if not pos: return
        entry=float(pos['entry'])
        self.best_favorable_price=min(float(self.best_favorable_price or entry),float(ltp))
        best_price=self.best_favorable_price
        profit=entry-best_price
        pos['best_profit_points']=profit
        stage=self.stage
        if profit>=800: target=best_price+70; stage='STEP_4_SL'
        elif profit>=600: target=best_price+100; stage='STEP_3_SL'
        elif profit>=400: target=best_price+150; stage='STEP_2_SL'
        elif profit>=200: target=best_price+150; stage='STEP_1_SL'
        else: target=self.active_sl
        tick_size=float(self.active_product.get('tick_size') or 0.5)
        target=round(math.floor(target/tick_size)*tick_size,8)
        if stage=='STEP_4_SL' and profit>=800 and not db.level5_sent(self.active_trade_id):
            try:
                if self.telegram(f"Level 5 reached for {pos['symbol']} (+{profit:.1f} points). Reply /close to square off."):
                    db.mark_level5(self.active_trade_id)
            except Exception as exc:
                self.log('WARN',f'Telegram level 5 message failed: {exc}')
        if target<self.active_sl:
            # At +200 points this sets the stop at entry-50, locking at least 50 gross points.
            # If the price already retraced through that level before this poll, close immediately.
            if float(ltp)>=target:
                self.log('WARN',f'Trailing stop level {target:.8f} was crossed before replacement; closing the position now.')
                self.square_off(stage)
                return
            self.cancel_stops()
            try:
                stop=self.order(self.active_product,'buy',self.active_qty,'limit',price=self.stop_limit_price(self.active_product,target),reduce_only=True,stop_price=target,client_order_id='bot-s-'+uuid.uuid4().hex[:20])
            except Exception:
                self.log('CRITICAL','Trailing stop replacement failed; attempting immediate reduce-only market close')
                try: self.square_off(self.stage)
                except Exception:
                    self.state['recovery_required']=True
                    db.update_settings(algo_enabled=0)
                    self.log('CRITICAL','Emergency close did not confirm after stop replacement failure. Inspect the Delta position immediately.')
                raise
            self.active_sl=target; self.stage=stage; pos.update({'sl':target,'stage':stage})
            db.set_trade_stop(self.active_trade_id,stop.get('id'),target,stage)
    def telegram(self,message):
        token=os.getenv('TELEGRAM_TOKEN'); chat=os.getenv('TELEGRAM_CHAT_ID')
        if not token or not chat: return False
        response=requests.post(f'https://api.telegram.org/bot{token}/sendMessage',json={'chat_id':chat,'text':message,'reply_markup':{'keyboard':[[{'text':'/close'}]],'resize_keyboard':True}},timeout=8)
        response.raise_for_status()
        return bool(response.json().get('ok'))

    def telegram_loop(self):
        token=os.getenv('TELEGRAM_TOKEN'); chat=os.getenv('TELEGRAM_CHAT_ID')
        if not token or not chat: return
        url=f'https://api.telegram.org/bot{token}'
        while not self.stop_event.is_set():
            try:
                response=requests.get(url+'/getUpdates',params={'offset':self.telegram_offset,'timeout':5},timeout=10)
                response.raise_for_status()
                for update in response.json().get('result',[]):
                    self.telegram_offset=update['update_id']+1
                    message=update.get('message') or {}
                    if str((message.get('chat') or {}).get('id')) != str(chat): continue
                    command=(message.get('text') or '').strip().split()[0].lower()
                    if command=='/close':
                        with self.lock:
                            db.update_settings(algo_enabled=0)
                            if not self.active_product: self.reconcile_startup()
                            if self.active_product: self.square_off('MANUAL_TELEGRAM_CLOSE',emergency=True)
                            self.telegram('Close request processed; automated entries are disabled.')
                    elif command=='/status':
                        p=self.state.get('position')
                        self.telegram(f"Bot {'ON' if db.get_settings()['algo_enabled'] else 'OFF'}; position: {p['symbol'] if p else 'flat'}")
            except Exception as exc:
                self.state['last_error']=str(exc)
                self.stop_event.wait(5)

    def reconcile_manual_exchange_close(self, trade):
        """Record a manual close only after Delta confirms flat and closing fills."""
        product_id=int(trade.get('product_id') or 0)
        quantity=abs(float(trade.get('quantity') or 0))
        if not product_id or quantity<=0:
            return False
        position=self.api.get('/v2/positions',{'product_id':str(product_id)},private=True)
        if not isinstance(position,dict) or abs(float(position.get('size') or 0))>0:
            return False
        known_ids={str(value) for value in json.loads(trade.get('order_ids') or '[]')}
        for key in ('entry_order_id','stop_order_id','exit_order_id'):
            if trade.get(key):
                known_ids.add(str(trade[key]))
        fills=self.api.get('/v2/fills',{
            'product_ids':str(product_id),
            'start_time':int(trade.get('opened_epoch') or 0)*1_000_000,
            'page_size':100
        },private=True)
        rows=fills if isinstance(fills,list) else fills.get('fills',[])
        rows=sorted(rows,key=lambda item:str(item.get('created_at') or item.get('timestamp') or item.get('t') or ''))
        remaining=quantity
        closing_quantity=0.0
        closing_notional=0.0
        closing_order_ids=set()
        for fill in rows:
            if fill.get('fill_type')!='normal':
                continue
            order_id=str(fill.get('order_id') or '')
            if not order_id or order_id in known_ids:
                continue
            side=str(fill.get('side') or '').lower()
            if side=='sell':
                return False
            if side!='buy':
                continue
            size=abs(float(fill.get('size') or 0))
            if size<=0:
                continue
            taken=min(size,remaining)
            closing_quantity+=taken
            closing_notional+=taken*float(fill.get('price') or 0)
            remaining-=taken
            closing_order_ids.add(order_id)
            if remaining<=1e-9:
                break
        if remaining>1e-9 or closing_quantity<=0:
            return False
        orders=self.api.get('/v2/orders',{'product_ids':str(product_id),'states':'open,pending'},private=True)
        orders=orders if isinstance(orders,list) else orders.get('orders',[])
        for order in orders:
            if order.get('stop_order_type') and str(order.get('client_order_id','')).startswith('bot-s-'):
                self.api.delete('/v2/orders',{'id':order['id'],'product_id':product_id})
        for order_id in closing_order_ids:
            db.add_trade_order(trade['id'],order_id)
        exit_price=closing_notional/closing_quantity
        pnl=self.realized_pnl_usd()
        db.close_trade(trade['id'],exit_price,'MANUAL_EXCHANGE_CLOSE',pnl)
        self.active_trade_id=None
        self.active_product=None
        self.active_qty=0
        self.active_sl=None
        self.test_trade_active=False
        self.best_favorable_price=None
        self.state['position']=None
        self.state['recovery_required']=False
        self.log('INFO','Recovered a manual Delta close from confirmed flat position and fills.')
        return True

    def reconcile_startup(self):
        """Restore a bot-owned BTC option position; block entries on ambiguous account state."""
        try:
            positions=self.api.get('/v2/positions/margined',{'contract_types':'call_options,put_options'},private=True)
            rows=positions if isinstance(positions,list) else ([positions] if isinstance(positions,dict) and 'size' in positions else positions.get('positions',[]))
            live=[p for p in rows if abs(float(p.get('size',0)))>0 and str(p.get('product_symbol','')).startswith(('C-BTC-','P-BTC-'))]
            trade=db.get_open_trade()
            if not trade:
                orders=self.api.get('/v2/orders',{'contract_types':'call_options,put_options','states':'open,pending','page_size':100},private=True)
                orders=orders if isinstance(orders,list) else orders.get('orders',[])
                bot_entries=[o for o in orders if str(o.get('client_order_id','')).startswith(('bot-e-','bot-m-'))]
                for order in bot_entries:
                    self.api.delete('/v2/orders',{'id':order['id'],'product_id':order['product_id']})
                if not live:
                    for order in orders:
                        if str(order.get('client_order_id','')).startswith('bot-s-'):
                            self.api.delete('/v2/orders',{'id':order['id'],'product_id':order['product_id']})
                if bot_entries:
                    db.update_settings(algo_enabled=0)
                    self.log('CRITICAL','Cancelled a pending bot entry left from an interrupted process; algo remains off pending reconciliation.')
                if live:
                    self.state['recovery_required']=True
                    db.update_settings(algo_enabled=0)
                    self.log('CRITICAL','Found a live BTC option position with no matching open bot trade. Algo disabled; manual reconciliation required.')
                elif bot_entries:
                    self.state['recovery_required']=False
                return
            position=next((p for p in live if int(p.get('product_id',-1))==int(trade.get('product_id') or -2)),None)
            if not position:
                stop_state=None
                if trade.get('stop_order_id'):
                    stop_state=self.api.get(f"/v2/orders/{trade['stop_order_id']}",private=True)
                if isinstance(stop_state,dict) and 'order' in stop_state: stop_state=stop_state['order']
                exit_state=None
                if trade.get('exit_order_id'):
                    exit_state=self.api.get(f"/v2/orders/{trade['exit_order_id']}",private=True)
                    if isinstance(exit_state,dict) and 'order' in exit_state: exit_state=exit_state['order']
                if isinstance(exit_state,dict) and exit_state.get('state')=='closed':
                    pnl=self.realized_pnl_usd(trade['exit_order_id'])
                    close_price=float(exit_state.get('average_fill_price') or self.filled_order_price(exit_state.get('id')) or trade.get('stop_price') or trade['entry_price'])
                    db.close_trade(trade['id'],close_price,trade.get('pending_exit_stage') or trade.get('stage') or 'INITIAL_600_SL',pnl)
                    self.log('INFO','Recovered a trade closed by its recorded market exit.')
                elif isinstance(stop_state,dict) and stop_state.get('state')=='closed':
                    pnl=self.realized_pnl_usd(trade['stop_order_id'])
                    stop_price=float(stop_state.get('average_fill_price') or self.filled_order_price(stop_state.get('id')) or trade.get('stop_price') or trade['entry_price'])
                    db.close_trade(trade['id'],stop_price,trade.get('stage') or 'INITIAL_600_SL',pnl)
                    self.log('INFO','Recovered a trade closed by its recorded stop order.')
                elif not live and self.reconcile_manual_exchange_close(trade):
                    return
                else:
                    self.state['recovery_required']=True
                    db.update_settings(algo_enabled=0)
                    self.log('CRITICAL','Database shows an open trade but Delta shows no matching position. Algo disabled; reconcile fills before resuming.')
                return
            products=self.products()
            product=next((p for p in products if int(p.get('id',-1))==int(trade['product_id'])),None)
            if not product:
                self.state['recovery_required']=True; db.update_settings(algo_enabled=0)
                self.log('CRITICAL','Could not resolve the active contract from Delta products; algo disabled.')
                return
            self.test_trade_active=False
            if trade.get('entry_order_id'):
                entry_order=self.api.get(f"/v2/orders/{trade['entry_order_id']}",private=True)
                if isinstance(entry_order,dict) and 'order' in entry_order: entry_order=entry_order['order']
                self.test_trade_active=str(entry_order.get('client_order_id','')).startswith('bot-test-e-')
            self.active_trade_id=trade['id']; self.active_product=product
            self.active_qty=abs(int(float(position.get('size',trade.get('quantity') or 0))))
            self.active_sl=float(trade.get('stop_price') or trade['entry_price']+600); self.best_favorable_price=float(trade['entry_price'])
            self.stage=trade.get('stage') or 'INITIAL_600_SL'
            self.state['position']={'symbol':trade['symbol'],'expiry':trade.get('expiry'),'option_type':trade.get('option_type'),'lot_size':trade['lot_size'],'entry':trade['entry_price'],'sl':self.active_sl,'stage':self.stage}
            orders=self.api.get('/v2/orders',{'product_ids':str(trade['product_id']),'states':'open,pending'},private=True)
            orders=orders if isinstance(orders,list) else orders.get('orders',[])
            bot_stops=[o for o in orders if str(o.get('client_order_id','')).startswith('bot-s-') and o.get('stop_order_type') and o.get('stop_price')]
            if not bot_stops:
                self.state['recovery_required']=True; db.update_settings(algo_enabled=0)
                self.log('CRITICAL','Active position has no bot stop order. Algo disabled; attempting to close the unprotected position.')
                if ORDERS_ENABLED: self.square_off('UNPROTECTED_RECOVERY')
            else:
                current_stop=min(bot_stops,key=lambda o:float(o['stop_price']))
                live_stop=float(current_stop['stop_price'])
                if live_stop>self.active_sl:
                    self.state['recovery_required']=True; db.update_settings(algo_enabled=0)
                    self.log('CRITICAL','Recovered stop is looser than the last recorded stop; algo disabled and close required.')
                    if ORDERS_ENABLED: self.square_off('UNPROTECTED_RECOVERY')
                    return
                if current_stop.get('stop_trigger_method')!='mark_price' and ORDERS_ENABLED:
                    try:
                        replacement=self.order(product,'buy',self.active_qty,'limit',price=self.stop_limit_price(product,live_stop),reduce_only=True,stop_price=live_stop,client_order_id='bot-s-'+uuid.uuid4().hex[:20])
                        if not replacement.get('id'):
                            raise RuntimeError('Delta did not return an order id for the replacement stop')
                        self.api.delete('/v2/orders',{'id':current_stop['id'],'product_id':trade['product_id']})
                        current_stop=replacement
                        self.log('INFO','Migrated recovered protective stop to mark-price triggering')
                    except Exception as exc:
                        self.log('ERROR',f'Could not migrate recovered stop to mark-price triggering; keeping existing stop: {exc}')
                self.active_sl=live_stop
                db.set_trade_stop(self.active_trade_id,current_stop['id'],self.active_sl,self.stage)
                self.state['position'].update({'sl':self.active_sl,'stage':self.stage})
                self.state['recovery_required']=False
                self.log('INFO',f"Recovered active position {trade['symbol']} with its stop order")
        except Exception as exc:
            self.state['recovery_required']=True
            db.update_settings(algo_enabled=0)
            self.log('CRITICAL',f'Position recovery failed; algo disabled: {exc}')

    def cycle(self):
        if self.test_trade_active:
            self.refresh_wallet()
            if self.state.get('recovery_required'):
                self.square_off('UNPROTECTED_RECOVERY')
                return
            if self.check_exchange_position(): return
            self.update_unrealized(self._last_exchange_position)
            ticker=self.api.get('/v2/tickers/'+self.active_product['symbol'])
            ltp=float(ticker.get('mark_price') or ticker.get('close') or 0)
            self.state['position'].update({'ltp':ltp,'pnl':self.state['position']['entry']-ltp})
            self.trail(ltp)
            return
        self.refresh_wallet()
        now=datetime.now(IST)
        if not self.weekend_allowed(now) and not self.test_trade_active:
            if self.active_product: self.square_off('WEEKEND_SQUARE_OFF')
            return
        managing_test_trade=self.test_trade_active
        settings=db.get_settings()
        frame=self.candles(settings['timeframe'])
        if len(frame)<3: return
        seconds={'1m':60,'15m':900,'30m':1800,'1h':3600}[settings['timeframe']]
        stamps=pd.to_numeric(frame.timestamp,errors='coerce')
        # Treat the last candle as in-progress; entries use the last closed candle only.
        closed_idx=len(frame)-1 if float(stamps.iloc[-1]) + seconds <= time.time() else len(frame)-2
        signal_frame=frame.iloc[:closed_idx+1].copy()
        trend,line=self.supertrend(signal_frame,int(settings['st_length']),float(settings['st_multiplier']))
        ticker=self.api.get('/v2/tickers/BTCUSD')
        spot=float(ticker.get('spot_price') or frame.close.iloc[-1]); closed_stamp=int(stamps.iloc[closed_idx])
        self.state.update({'trend':trend,'supertrend':line,'spot':spot,'running':True,'last_error':None})
        if self.active_product:
            if self.state.get('recovery_required'):
                self.square_off('UNPROTECTED_RECOVERY')
                return
            if self.check_exchange_position():
                return
            self.update_unrealized(self._last_exchange_position)
            ticker=self.api.get('/v2/tickers/'+self.active_product['symbol'])
            ltp=float(ticker.get('mark_price') or ticker.get('close') or 0)
            self.state['position'].update({'ltp':ltp,'pnl':self.state['position']['entry']-ltp})
            self.trail(ltp)
        now=datetime.now(IST)
        if not self.weekend_allowed(now) and not self.test_trade_active:
            if self.active_product: self.square_off('WEEKEND_SQUARE_OFF')
            return
        signal_age=time.time()-(closed_stamp+seconds)
        fresh_signal = self.last_signal_candle != closed_stamp and 0<=signal_age<=30
        previous_trend,_=self.supertrend(signal_frame.iloc[:-1],int(settings['st_length']),float(settings['st_multiplier'])) if len(signal_frame)>int(settings['st_length'])+2 else (None,None)
        is_flip=trend is not None and previous_trend is not None and trend!=previous_trend
        if not managing_test_trade and not self.state.get('recovery_required'):
            opposite=self.active_product and ((trend=='BULLISH' and self.state['position']['option_type']=='CALL') or (trend=='BEARISH' and self.state['position']['option_type']=='PUT'))
            if opposite:
                self.square_off('ST_FLIP_EXIT')
                if settings['algo_enabled'] and not self.active_product and is_flip and fresh_signal: self.enter_short(trend,spot,settings)
            elif settings['algo_enabled'] and not self.active_product and is_flip and fresh_signal:
                self.enter_short(trend,spot,settings)
        if is_flip and fresh_signal:
            self.last_signal_candle=closed_stamp

    def run(self):
        self.log('INFO','Bot engine started; execution is disabled until explicitly configured')
        with self.lock: self.reconcile_startup()
        while not self.stop_event.is_set():
            with self.lock: self.call(self.cycle)
            self.stop_event.wait(1 if self.active_product else 5)
    def start(self):
        if self.started: return
        self.started=True
        threading.Thread(target=self.run,daemon=True,name='delta-bot').start()
        threading.Thread(target=self.telegram_loop,daemon=True,name='delta-telegram').start()
    def stop(self): self.stop_event.set()

bot=TradingBot()
