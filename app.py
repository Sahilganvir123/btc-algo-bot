import os
import uuid
import hmac
import ipaddress
from datetime import datetime, timedelta
from pathlib import Path
from flask import Flask, Response, jsonify, render_template, request
from dotenv import dotenv_values, load_dotenv
import database as db
from bot_engine import bot, Delta, IST, ORDERS_ENABLED, LIVE, BASE

load_dotenv(Path(__file__).with_name('.env')); db.init_db()
ENV_SETTINGS=dotenv_values(Path(__file__).with_name('.env'))
MAX_LOTS=int(ENV_SETTINGS.get('MAX_LOTS') or os.getenv('MAX_LOTS') or 1000)
USD_INR_RATE=float(ENV_SETTINGS.get('USD_INR_RATE') or os.getenv('USD_INR_RATE') or 85)
app=Flask(__name__); app.secret_key=os.getenv('FLASK_SECRET_KEY','local-dashboard')
api=Delta()
_PRODUCT_CONTRACT_VALUES = {}
DASHBOARD_USER=os.getenv('DASHBOARD_USERNAME','admin')
DASHBOARD_PASSWORD=os.getenv('DASHBOARD_PASSWORD','')

@app.before_request
def dashboard_access():
    try: loopback=ipaddress.ip_address(request.remote_addr or '127.0.0.1').is_loopback
    except ValueError: loopback=False
    if not loopback and not DASHBOARD_PASSWORD:
        return 'Set a dashboard password before allowing network access.',403
    if DASHBOARD_PASSWORD:
        auth=request.authorization
        user_ok=auth and hmac.compare_digest(auth.username or '',DASHBOARD_USER)
        pass_ok=auth and hmac.compare_digest(auth.password or '',DASHBOARD_PASSWORD)
        if not (user_ok and pass_ok):
            return Response('Authentication required',401,{'WWW-Authenticate':'Basic realm="Delta bot dashboard"'})

@app.get('/')
def index(): return render_template('index.html')

@app.get('/api/state')
def state():
    with db.connect() as con:
        settings=dict(con.execute('SELECT * FROM settings WHERE id=1').fetchone())
        trades=[dict(r) for r in con.execute('SELECT * FROM trades ORDER BY id DESC LIMIT 30')]
        logs=[dict(r) for r in con.execute('SELECT * FROM bot_logs ORDER BY id DESC LIMIT 50')]
        snaps=[dict(r) for r in con.execute('SELECT * FROM wallet_snapshots ORDER BY id DESC LIMIT 300')]
        counts={r['exit_stage']:r['n'] for r in con.execute("SELECT exit_stage,COUNT(*) n FROM trades WHERE status='CLOSED' GROUP BY exit_stage")}
        total=con.execute("SELECT COUNT(*) n FROM trades").fetchone()['n']
        level5=con.execute("SELECT value FROM counters WHERE name='level5_notifications_count'").fetchone()['value']
    mode='TESTNET' if 'testnet' in BASE.lower() else 'PRODUCTION'
    wallet=bot.state.get('wallet_usd')
    return jsonify({**bot.state,'settings':settings,'trades':trades,'logs':logs,'wallet_history':list(reversed(snaps)),
      'stats':{'total':total,'initial':counts.get('INITIAL_600_SL',0),'step1':counts.get('STEP_1_SL',0),'step2':counts.get('STEP_2_SL',0),'step3':counts.get('STEP_3_SL',0),'step4':counts.get('STEP_4_SL',0),'flip':counts.get('ST_FLIP_EXIT',0),'level5':level5},
      'wallet_inr':wallet*USD_INR_RATE if wallet is not None else None,'fx_rate':USD_INR_RATE,'mode':mode,
      'orders_enabled':ORDERS_ENABLED,'max_lots':MAX_LOTS,'ist':datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')})

@app.post('/api/check-demo')
def check_demo():
    if 'testnet' not in BASE.lower():
        return jsonify(ok=False,error='The configured Delta host is not a demo/testnet host.'),409
    try:
        ticker=api.get('/v2/tickers/BTCUSD')
        wallet=api.get('/v2/wallet/balances',private=True)
        positions=api.get('/v2/positions/margined',{'contract_types':'call_options,put_options'},private=True)
        balances=wallet if isinstance(wallet,list) else wallet.get('results',wallet.get('balances',[]))
        open_positions=positions if isinstance(positions,list) else ([positions] if isinstance(positions,dict) and 'size' in positions else positions.get('positions',[]))
        wallet_summary=bot.apply_wallet_balances(wallet)
        return jsonify(ok=True,mode='TESTNET',btc_spot=ticker.get('spot_price') or ticker.get('close'),
          wallet_assets=sorted({str(item.get('asset_symbol','')) for item in balances if item.get('asset_symbol')}),
          wallet_balance=wallet_summary['balance'],wallet_available=wallet_summary['available'],wallet_asset=wallet_summary['asset'],
          open_btc_positions=sum(1 for item in open_positions if abs(float(item.get('size',0)))>0))
    except Exception as exc:
        db.log('ERROR',f'Demo connection check failed: {exc}')
        return jsonify(ok=False,error=str(exc)),502


def _account_position_rows():
    data=api.get('/v2/positions/margined',private=True)
    if isinstance(data,list): return data
    if isinstance(data,dict) and 'size' in data: return [data]
    if isinstance(data,dict): return data.get('positions',data.get('results',[]))
    return []

@app.get('/api/account-positions')
def account_positions():
    try:
        rows=_account_position_rows(); positions=[]; totals={}; basis_totals={}
        for p in rows:
            size=float(p.get('size') or 0)
            if not size: continue
            product=p.get('product') or {}
            symbol=str(p.get('product_symbol') or product.get('symbol') or 'Unknown')
            settle=product.get('settling_asset') or p.get('settling_asset') or {}
            asset=str(settle.get('symbol') or p.get('settling_asset_symbol') or 'USD').upper()
            margin=float(p.get('margin') or 0)
            contract_type=str(product.get('contract_type') or p.get('contract_type') or '').lower()
            is_option=contract_type in ('call_options','put_options') or symbol.startswith(('C-','P-'))
            entry=float(p.get('entry_price') or 0); mark=float(p.get('mark_price') or 0)
            if is_option:
                contract_value=float(p.get('contract_value') or product.get('contract_value') or _PRODUCT_CONTRACT_VALUES.get(symbol) or 0)
                if contract_value<=0:
                    info=api.get('/v2/products/'+symbol)
                    _PRODUCT_CONTRACT_VALUES[symbol]=float(info.get('contract_value') or 0)
                    contract_value=_PRODUCT_CONTRACT_VALUES[symbol]
                if contract_value<=0 or entry<=0 or mark<=0:
                    raise RuntimeError('Delta did not return entry, mark, or contract value for '+symbol)
                # Delta's short-option unrealized_pnl is unsigned. Apply signed
                # position size to the mark-price change to match position P&L.
                pnl=(mark-entry)*size*contract_value
                basis=entry*abs(size)*contract_value
                pnl_reference='Delta mark price'
            else:
                pnl=float(p.get('unrealized_pnl') or 0)
                basis=margin
                pnl_reference='Delta API'
            totals[asset]=totals.get(asset,0.0)+pnl
            basis_totals[asset]=basis_totals.get(asset,0.0)+basis
            pnl_pct=(pnl/basis*100) if basis>0 else None
            pnl_inr=pnl*USD_INR_RATE if asset=='USD' else None
            try: expiry=datetime.strptime(symbol.rsplit('-',1)[-1],'%d%m%y').date().isoformat()
            except ValueError: expiry=product.get('settlement_time') or ''
            positions.append({'product_id':p.get('product_id') or product.get('id'),'symbol':symbol,'size':size,'side':'LONG' if size>0 else 'SHORT','entry_price':p.get('entry_price'),'mark_price':p.get('mark_price'),'unrealized_pnl':pnl,'unrealized_pnl_inr':pnl_inr,'margin':margin,'pnl_pct':pnl_pct,'settling_asset':asset,'pnl_reference':pnl_reference,'expiry':expiry,'liquidation_price':p.get('liquidation_price')})
        return jsonify(ok=True,positions=positions,total_open_positions=len(positions),pnl_by_asset=totals,pnl_basis_by_asset=basis_totals,fx_rate=USD_INR_RATE,as_of=datetime.now(IST).strftime('%H:%M:%S'),mode='TESTNET' if 'testnet' in BASE.lower() else 'PRODUCTION')
    except Exception as exc:
        return jsonify(ok=False,error=str(exc)),502

@app.post('/api/demo-test-trade')
def demo_test_trade():
    if 'testnet' not in BASE.lower() or LIVE:
        return jsonify(ok=False,error='The one-lot test trade is available only on Delta demo/testnet.'),409
    if not ORDERS_ENABLED:
        return jsonify(ok=False,error='Demo order execution is disabled. Set ORDER_EXECUTION_ENABLED=true and restart the app.'),409
    data=request.get_json(force=True); option_type=str(data.get('option_type','')).upper()
    if option_type not in ('CALL','PUT'):
        return jsonify(ok=False,error='Choose CALL or PUT.'),400
    try:
        with bot.lock:
            if not db.get_settings()['algo_enabled']:
                return jsonify(ok=False,error='Turn the algo ON before placing a demo test trade.'),409
            if bot.active_product:
                return jsonify(ok=False,error='A position is already active; wait until it closes before placing a demo test trade.'),409
            if bot.state.get('recovery_required'):
                return jsonify(ok=False,error='Resolve the account position recovery state before placing a demo test trade.'),409
            ticker=api.get('/v2/tickers/BTCUSD'); spot=float(ticker.get('spot_price') or ticker.get('close') or 0)
            if spot<=0: raise RuntimeError('BTC spot price is unavailable.')
            today=datetime.now(IST).date(); product=None; expiry=None; selected=None
            for days in sorted(range(7,15),key=lambda n:(abs(n-10),n)):
                candidate_date=today+timedelta(days=days)
                chain=api.get('/v2/tickers',{'contract_types':'call_options,put_options','underlying_asset_symbols':'BTC','expiry_date':candidate_date.strftime('%d-%m-%Y')})
                chain=chain if isinstance(chain,list) else chain.get('tickers',[])
                prefix='C-BTC-' if option_type=='CALL' else 'P-BTC-'
                candidates=[x for x in chain if str(x.get('symbol','')).startswith(prefix) and x.get('product_id') and float(x.get('strike_price') or 0)>0]
                if candidates:
                    selected=min(candidates,key=lambda x:abs(float(x.get('strike_price') or 0)-spot))
                    product={'id':int(selected['product_id']),'symbol':selected['symbol']}; expiry=candidate_date.isoformat(); break
            if not product: raise RuntimeError('No BTC option expiry was found between 7 and 14 days from today.')
            rows=_account_position_rows()
            if any(int(p.get('product_id') or -1)==product['id'] and abs(float(p.get('size') or 0))>0 for p in rows):
                return jsonify(ok=False,error='This exact contract already has an open position; refusing to add another test lot.'),409
            product_info=api.get('/v2/products/'+product['symbol']); tick=float(product_info.get('tick_size') or 0.5)
            if product_info.get('state') not in (None,'live') or product_info.get('trading_status') not in (None,'operational'):
                raise RuntimeError('Selected ATM contract is not currently operational on Delta; no order was placed.')
            product_info.update({'id':product['id'],'symbol':product['symbol']})
            try: entry_order=bot.order(product,'sell',1,'market',client_order_id='bot-test-e-'+uuid.uuid4().hex[:16])
            except Exception as exc: raise RuntimeError(f'Demo entry rejected: {exc}') from exc
            entry_order_id=entry_order.get('id') if isinstance(entry_order,dict) else None
            deadline=__import__('time').time()+10; live={}
            while __import__('time').time()<deadline:
                live=api.get('/v2/positions',{'product_id':str(product['id'])},private=True)
                if isinstance(live,dict) and abs(float(live.get('size') or 0))>=1: break
                __import__('time').sleep(0.5)
            size=abs(int(float(live.get('size') or 0))) if isinstance(live,dict) else 0
            if size!=1:
                raise RuntimeError('Could not confirm exactly one filled demo contract; check Delta positions before retrying.')
            entry=float(live.get('entry_price') or (entry_order.get('average_fill_price') if isinstance(entry_order,dict) else 0) or 0)
            if entry<=0: raise RuntimeError('Delta did not return the filled entry price.')
            initial_stop=round(round((entry+600)/tick)*tick,8)
            try:
                trade_id=db.open_trade(product['symbol'],expiry,option_type,1,entry,product['id'],1,entry_order_id)
            except Exception:
                bot.order(product_info,'buy',1,'market',reduce_only=True,emergency=True,client_order_id='bot-test-x-'+uuid.uuid4().hex[:16])
                raise
            bot.active_trade_id=trade_id; bot.active_product=product_info; bot.active_qty=1; bot.test_trade_active=True; bot.best_favorable_price=entry
            bot.active_sl=initial_stop; bot.stage='INITIAL_600_SL'
            bot.state['position']={'symbol':product['symbol'],'expiry':expiry,'option_type':option_type,'lot_size':1,'entry':entry,'sl':initial_stop,'stage':'INITIAL_600_SL'}
            try:
                stop_limit=bot.stop_limit_price(product_info,initial_stop)
                stop_order=bot.order(product_info,'buy',1,'limit',price=stop_limit,reduce_only=True,stop_price=initial_stop,client_order_id='bot-s-'+uuid.uuid4().hex[:20])
                db.set_trade_stop(trade_id,stop_order.get('id'),initial_stop,'INITIAL_600_SL')
            except Exception as exc:
                bot.state['recovery_required']=True; db.update_settings(algo_enabled=0)
                try: bot.square_off('INITIAL_600_SL',emergency=True)
                except Exception: bot.log('CRITICAL','Demo test stop placement and emergency close failed; inspect the Delta position immediately.')
                raise RuntimeError(f'Demo protective stop rejected: {exc}') from exc
            return jsonify(ok=True,mode='TESTNET',symbol=product['symbol'],expiry=expiry,strike=float(selected['strike_price']),option_type=option_type,side='SELL',size=1,order_id=entry_order_id,order_state=entry_order.get('state') if isinstance(entry_order,dict) else None,entry_price=entry,stop_loss=initial_stop,stop_limit=stop_limit,take_profit=None,trailing='Same as algo: +200/+400/+600/+800 point stages; protective stop-limit uses a 2% execution buffer; no fixed take-profit.')
    except Exception as exc:
        db.log('ERROR',f'Demo one-lot test trade failed: {exc}')
        return jsonify(ok=False,error=str(exc)),502

@app.post('/api/close-all')
def close_all_account_positions():
    if 'testnet' not in BASE.lower() or LIVE:
        return jsonify(ok=False,error='Close all is currently restricted to the configured demo/testnet account.'),409
    try:
        with bot.lock:
            db.update_settings(algo_enabled=0)
            closed_count=0
            if bot.active_product:
                bot.square_off('MANUAL_EMERGENCY_CLOSE',emergency=True)
                closed_count=1
            api.delete('/v2/orders/all')
            rows=_account_position_rows(); closed_count+=len(rows); close_result={}
            if rows:
                user_id=next((p.get('user_id') for p in rows if p.get('user_id') is not None),None)
                if user_id is None: raise RuntimeError('Delta did not return a user id for open positions; positions were not submitted for close.')
                close_result=api.post('/v2/positions/close_all',{'close_all_portfolio':True,'close_all_isolated':True,'user_id':int(user_id)})
            skipped=close_result.get('skipped_products',[]) if isinstance(close_result,dict) else []
            bot.state['position']=None; bot.state['recovery_required']=bool(skipped or db.get_open_trade())
            db.log('INFO',f'Close all requested for {closed_count} account position(s); skipped products: {len(skipped)}')
            return jsonify(ok=True,closed_count=closed_count,skipped_products=skipped,orders_cancelled=True)
    except Exception as exc:
        db.log('ERROR',f'Close all account positions failed: {exc}')
        return jsonify(ok=False,error=str(exc)),502

@app.post('/api/settings')
def settings():
    data=request.get_json(force=True)
    try:
        lot=int(data.get('lot_size',1)); length=int(data.get('st_length',10)); mult=float(data.get('st_multiplier',3)); tf=data.get('timeframe','15m')
        if not 1<=lot<=MAX_LOTS or not 2<=length<=100 or not .1<=mult<=20 or tf not in ('1m','15m','30m','1h'): raise ValueError(f"Settings outside allowed range (max lots: {MAX_LOTS})")
    except (TypeError,ValueError) as e:
        return jsonify(error=str(e)),400
    return jsonify(db.update_settings(lot_size=lot,st_length=length,st_multiplier=mult,timeframe=tf))

@app.post('/api/algo')
def algo():
    value=request.get_json(force=True).get('enabled')
    if not isinstance(value,bool): return jsonify(ok=False,error='enabled must be true or false'),400
    enabled=value
    if enabled and not ORDERS_ENABLED:
        return jsonify(ok=False,error='Order execution is disabled. Review .env and explicitly set ORDER_EXECUTION_ENABLED=true first.'),409
    if enabled and 'testnet' not in BASE.lower() and not LIVE:
        return jsonify(ok=False,error='Production trading remains locked. Set LIVE_TRADING_ENABLED=true only if you explicitly intend to trade live.'),409
    if enabled and bot.state.get('recovery_required'):
        return jsonify(ok=False,error='The exchange position state needs reconciliation before the algo can be enabled.'),409
    db.update_settings(algo_enabled=int(enabled)); db.log('INFO',f"Algo {'enabled' if enabled else 'disabled'}")
    return jsonify(ok=True,algo_enabled=enabled)

@app.post('/api/square-off')
def square_off():
    try:
        with bot.lock:
            db.update_settings(algo_enabled=0)
            if not bot.active_product: bot.reconcile_startup()
            if bot.active_product: bot.square_off('MANUAL_EMERGENCY_CLOSE',emergency=True)
            else:
                positions=api.get('/v2/positions/margined',{'contract_types':'call_options,put_options'},private=True)
                rows=positions if isinstance(positions,list) else ([positions] if isinstance(positions,dict) and 'size' in positions else [])
                if any(abs(float(p.get('size',0)))>0 and str(p.get('product_symbol','')).startswith(('C-BTC-','P-BTC-')) for p in rows):
                    raise RuntimeError('A BTC option position exists but cannot be matched to a bot trade. Review Delta and the local database before closing it.')
        return jsonify(ok=True)
    except Exception as e:
        db.log('ERROR',f'Emergency close failed: {e}')
        return jsonify(ok=False,error=str(e)),502

if __name__=='__main__':
    host=os.getenv('HOST','127.0.0.1')
    if host not in ('127.0.0.1','localhost','::1') and not DASHBOARD_PASSWORD:
        raise RuntimeError('Set DASHBOARD_PASSWORD before binding the dashboard to a network interface.')
    db.init_db(); bot.start(); app.run(host=host,port=int(os.getenv('PORT','5000')),debug=False,threaded=True)
