"""Identity, coverage and PostgreSQL round-trip checks for durable equity data."""
import os
import uuid
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from app.services.strategy_v2.equity_data import validate_frame
from app.routes import fundamental_sync as data_routes


def sample():
    return pd.DataFrame(dict(open=[10., 11.], high=[12., 13.], low=[9., 10.],
                             close=[11., 12.], volume=[100., 200.]),
                        index=pd.date_range('2025-01-02', periods=2))


@pytest.mark.parametrize('column,value', [('close',float('nan')),('volume',-1),('high',5),('split_ratio',0)])
def test_invalid_provider_candles_are_rejected(column,value):
    frame = sample()
    frame[column]=value
    with pytest.raises(ValueError):
        validate_frame(frame)


integration = pytest.mark.skipif('qd_governance_test_' not in os.getenv('DATABASE_URL',''), reason='Requires isolated governance database')


@pytest.mark.parametrize('name,kwargs', [
    ('market_fundamentals',{'market':'HKStock'}),
    ('sync_market_fundamentals',{'market':'HKStock'}),
    ('schedule_market_fundamentals',{'market':'HKStock'}),
    ('cancel_market_fundamentals',{'market':'HKStock'}),
])
def test_administrative_data_routes_reject_unauthenticated_and_regular_users(monkeypatch,name,kwargs):
    from flask import Flask
    from app.routes import fundamental_sync as routes
    from app.utils import auth
    application=Flask(__name__)
    view=getattr(routes,name)
    with application.test_request_context('/'):
        assert application.make_response(view(**kwargs)).status_code==401
    monkeypatch.setattr(auth,'verify_token',lambda token:dict(user_id=7,_verified_user_role='user'))
    with application.test_request_context('/',headers={'Authorization':'Bearer test'}):
        assert application.make_response(view(**kwargs)).status_code==403


@integration
def test_fundamental_revision_preserves_original_and_identity():
    from app.services.fundamental_sync import query
    from app.services.fundamental_data import FundamentalDataService
    symbol='T'+uuid.uuid4().hex[:8].upper()
    asset=query('''INSERT INTO qd_market_assets(asset_key,market,symbol,name,asset_class,product_type)
        VALUES(%s,'USStock',%s,'Test','equity','equity') RETURNING id''',(symbol,symbol))
    payload=dict(market='USStock',symbol=symbol,period_end=date(2025,1,1),available_at=date(2025,2,1),source='test',net_income=10)
    try:
        FundamentalDataService.upsert(payload)
        FundamentalDataService.upsert({**payload,'net_income':20})
        row=query('SELECT id,asset_id FROM qd_fundamental_snapshots WHERE symbol=%s',(symbol,))
        assert row['asset_id']==asset['id']
        revisions=query('SELECT payload FROM qd_fundamental_revisions WHERE snapshot_id=%s ORDER BY id',(row['id'],),True)
        assert [r['payload']['net_income'] for r in revisions]==[10,20]
        historical = FundamentalDataService._load_rows('USStock',symbol,'2025-03-01')
        assert [r['net_income'] for r in historical]==[10]
        later = FundamentalDataService._load_rows('USStock',symbol,'2099-01-01')
        assert [r['net_income'] for r in later]==[10,20]
        from app.services.fundamental_coverage import member_coverage
        FundamentalDataService.upsert({**payload,'net_income':None})
        members=[dict(market='USStock',symbol=symbol)]
        assert member_coverage(members,['net_income'],'2025-03-01')[0]['missing']==[]
        assert member_coverage(members,['net_income'],'2099-01-01')[0]['missing']==['net_income']
    finally:
        query('DELETE FROM qd_fundamental_revisions WHERE payload->>\'symbol\'=%s',(symbol,))
        query('DELETE FROM qd_fundamental_snapshots WHERE symbol=%s',(symbol,))
        query('DELETE FROM qd_market_assets WHERE id=%s',(asset['id'],))


@integration
def test_market_jobs_are_idempotent_and_paginate(monkeypatch):
    from app.services import fundamental_sync as sync
    from app.services.market import data_scope
    uid=sync.query('INSERT INTO qd_users(username,password_hash) VALUES(%s,%s) RETURNING id',('gov-'+uuid.uuid4().hex,'!'))['id']
    members=[dict(market='USStock',symbol='T'+uuid.uuid4().hex[:8].upper()) for _ in range(23)]
    monkeypatch.setattr(data_scope,'market_members',lambda market:members)
    monkeypatch.setattr(sync,'get_fundamental_data_service',lambda:SimpleNamespace(sync_current=lambda **kwargs:None))
    try:
        job=sync.start_job(uid,market='USStock',mode='current',incremental=False,auto_update=True)
        assert sync.market_status(uid,'USStock')['schedule']['enabled']
        assert not sync.start_job(uid,market='USStock',mode='current',incremental=False)['started']
        result=sync.market_status(uid,'USStock',page=2,page_size=20)
        assert len(result['coverage']['items'])==3 and result['job']['total']==23
        assert sync.run_one()
        assert sync.market_status(uid,'USStock')['job']['counts']['success']==1
        sync.set_schedule(uid,None,True,mode='current',market='USStock')
        assert sync.market_status(uid,'USStock')['schedule']['enabled']
        assert sync.market_status(uid,'USStock')['schedule']['include_new'] is False
        sync.set_schedule(uid,None,True,mode='current',market='USStock',include_new=True)
        assert sync.market_status(uid,'USStock')['schedule']['include_new'] is True
        sync.cancel_market('USStock')
        assert not sync.run_one()
        assert sync.market_status(uid,'USStock')['job']['status']=='cancelled'
    finally:
        sync.query('DELETE FROM qd_fundamental_sync_jobs WHERE user_id=%s',(uid,))
        sync.query('DELETE FROM qd_users WHERE id=%s',(uid,))


def test_price_adjustments_do_not_require_broker_rules():
    from app.services.strategy_v2.equity import signal_factors,adjusted_history
    raw=sample().assign(split_ratio=[1.,2.],cash_dividend=0.)
    factors=signal_factors(raw,'00700.HK')
    adjusted=adjusted_history(factors,raw[['open','high','low','close','volume']].copy(),raw.index[-1])
    assert adjusted.close.tolist()==[5.5,12.]
    assert adjusted.volume.tolist()==[200.,200.]


def test_cn_closed_bar_uses_exchange_calendar():
    from datetime import datetime,timezone
    from app.services.strategy_runtime.candle_readiness import expected_bar,frame_covers_bar
    # Saturday still references Friday's completed local session.
    cutoff=expected_bar({'market':'CNStock'},'1d',datetime(2024,6,15,2,tzinfo=timezone.utc))
    frame=sample().iloc[:1].copy()
    frame.index=pd.DatetimeIndex(['2024-06-13 16:00:00'])
    assert frame_covers_bar(frame,{'market':'CNStock'},'1d',cutoff)
    frame.index=pd.DatetimeIndex(['2024-06-12 16:00:00'])
    assert not frame_covers_bar(frame,{'market':'CNStock'},'1d',cutoff)


@pytest.mark.parametrize('value',[float('nan'),float('inf'),True,'1,000'])
def test_invalid_financial_values_do_not_reach_database(monkeypatch,value):
    from app.services.fundamental_data import FundamentalDataService
    monkeypatch.setattr(FundamentalDataService,'ensure_schema',lambda:pytest.fail('Invalid payload must not reach DB'))
    with pytest.raises(ValueError,match='invalidFields'):
        FundamentalDataService.upsert(dict(net_income=value))


def test_financial_provider_aliases_match_price_provider():
    from app.services.fundamental_data import _yfinance_history_symbol
    from app.services.strategy_v2.equity_data import yahoo_symbol
    for market,symbol in [('USStock','BRK.B'),('USStock','BRK-B'),('HKStock','HK.00700'),('HKStock','700.HK')]:
        assert _yfinance_history_symbol(market,symbol)==yahoo_symbol(market,symbol)


def test_indicator_candles_and_quote_keep_using_live_provider(monkeypatch):
    from app.services.kline import KlineService,DataSourceFactory
    service=KlineService()
    service.cache=SimpleNamespace(get=lambda *a:None,set=lambda *a:None)
    candle=dict(time=1780000000,open=10,high=12,low=9,close=11,volume=100)
    monkeypatch.setattr(DataSourceFactory,'get_kline',lambda **kw:[candle])
    monkeypatch.setattr(DataSourceFactory,'get_ticker',lambda *a,**kw:dict(last=12,timestamp=1780000010,source='test_live'))
    assert service.get_kline('USStock','AAPL','1H')==[candle]
    result=service.get_realtime_price('USStock','AAPL',force_refresh=True)
    assert result['price']==12 and result['timestamp']==1780000010


@pytest.mark.parametrize('market,now,expected',[
    ('USStock','2025-01-06T20:00:00Z','2025-01-06 22:00:00'),
    ('USStock','2025-07-07T19:00:00Z','2025-07-07 21:00:00'),
    ('USStock','2025-11-27T20:00:00Z','2025-11-28 19:00:00'),
    ('USStock','2025-11-28T19:00:00Z','2025-12-01 22:00:00'),
    ('HKStock','2025-01-06T07:00:00Z','2025-01-06 09:00:00'),
    ('CNStock','2025-01-06T06:00:00Z','2025-01-06 08:00:00'),
])
def test_update_follows_market_close_dst_and_holidays(market,now,expected):
    from app.services.market_schedule import next_rebalance_run
    assert next_rebalance_run(market,'daily',pd.Timestamp(now).to_pydatetime(),data_delay_minutes=60)==pd.Timestamp(expected).to_pydatetime()


def test_current_and_legacy_financial_ratios_have_same_factor_units(monkeypatch):
    from app.services.fundamental_data import FundamentalDataService,normalize_stored_observation
    service=FundamentalDataService()
    monkeypatch.setattr(service,'upsert',lambda payload:None)
    raw=dict(roe=12.5,revenue_growth=-3,market_cap=100,source='test')
    current=service.persist_analysis_payload(market='USStock',symbol='AAPL',raw=raw)
    assert current['return_on_equity']==pytest.approx(.125)
    assert current['revenue_growth']==pytest.approx(-.03)
    legacy=normalize_stored_observation(dict(return_on_equity=12.5,revenue_growth=-3,metadata_json={'analysisPayload':raw}))
    assert legacy['return_on_equity']==current['return_on_equity']
    normalized=normalize_stored_observation({**current,'metadata_json':current['metadata']})
    assert normalized['return_on_equity']==current['return_on_equity']


def test_current_cross_currency_values_are_not_mislabeled(monkeypatch):
    from app.services.fundamental_data import FundamentalDataService,normalize_stored_observation
    service=FundamentalDataService()
    monkeypatch.setattr(service,'upsert',lambda payload:None)
    raw=dict(market_cap=1000,quote_currency='HKD',net_income=10,
             financial_statements={'_meta':{'currency':'CNY'}})
    result=service.persist_analysis_payload(market='HKStock',symbol='00700',raw=raw)
    assert result['currency']=='HKD' and result['market_cap']==1000
    assert result['net_income'] is None
    assert result['metadata']['analysisPayload']['net_income']==10
    assert result['metadata']['currencyConversion']=='unavailable'
    legacy=normalize_stored_observation(dict(market='HKStock',currency='CNY',net_income=10,
        metadata_json={'analysisPayload':raw}))
    assert legacy['net_income'] is None


@integration
def test_refresh_without_financial_changes_does_not_duplicate_revisions():
    from app.services.fundamental_data import FundamentalDataService
    from app.services.fundamental_sync import query
    symbol='T'+uuid.uuid4().hex[:8].upper()
    payload=dict(market='USStock',symbol=symbol,period_end=date(2025,1,1),available_at=date(2025,2,1),source='test',net_income=10)
    try:
        FundamentalDataService.upsert({**payload,'source_version':'2025-03-01','metadata':{'collectedAt':'2025-03-01'}})
        FundamentalDataService.upsert({**payload,'source_version':'2025-03-02','metadata':{'collectedAt':'2025-03-02'}})
        row=query('SELECT id FROM qd_fundamental_snapshots WHERE symbol=%s',(symbol,))
        assert query('SELECT COUNT(*) AS n FROM qd_fundamental_revisions WHERE snapshot_id=%s',(row['id'],))['n']==1
        FundamentalDataService.upsert({**payload,'net_income':11})
        assert query('SELECT COUNT(*) AS n FROM qd_fundamental_revisions WHERE snapshot_id=%s',(row['id'],))['n']==2
    finally:
        query('DELETE FROM qd_fundamental_revisions WHERE payload->>\'symbol\'=%s',(symbol,))
        query('DELETE FROM qd_fundamental_snapshots WHERE symbol=%s',(symbol,))


def test_bulk_dispatcher_checks_schedules_then_obeys_global_gate(monkeypatch):
    from app.tasks.fundamental_sync import fundamental_sync_tick
    from app.services.market import provider_gate
    from app.services import fundamental_sync
    calls=[]
    monkeypatch.setattr(fundamental_sync,'enqueue_scheduled',lambda:calls.append('financial_schedule'))
    monkeypatch.setattr(provider_gate,'acquire_batch',lambda:'test-token')
    monkeypatch.setattr(provider_gate,'release_batch',lambda token:None)
    monkeypatch.setattr(provider_gate,'admit',lambda:False)
    monkeypatch.setattr(fundamental_sync,'run_one',lambda:pytest.fail('Cooldown must block provider work'))
    assert not fundamental_sync_tick.run()['processed']
    assert calls==['financial_schedule']
    monkeypatch.setattr(provider_gate,'admit',lambda:True)
    monkeypatch.setattr(fundamental_sync,'run_one',lambda:False)
    monkeypatch.setattr(fundamental_sync,'run_one',lambda:True)
    monkeypatch.setattr(fundamental_sync_tick,'apply_async',lambda **kw:calls.append(kw))
    assert fundamental_sync_tick.run()['processed']
    assert calls[-1]==dict(countdown=5)


def test_signal_history_uses_current_provider_data(monkeypatch):
    from app.services.strategy_v2 import market_data
    cutoff=pd.Timestamp('2025-01-06 23:59:59')
    monkeypatch.setattr(market_data,'_market_bar_cutoff',lambda *a,**kw:cutoff)
    monkeypatch.setattr(market_data,'_cache',SimpleNamespace(get=lambda _:None,put=lambda *a:None))
    fetched=[]
    def provider(**kwargs):
        fetched.append(kwargs)
        frame=sample()
        frame.loc[pd.Timestamp('2025-01-06')]=[11,100,10,99,200]
        return [dict(time=int(t.timestamp()),**row.to_dict()) for t,row in frame.iterrows()]
    monkeypatch.setattr(market_data.DataSourceFactory,'get_kline',provider)
    result=market_data._load_strategy_frame_uncached('USStock','AAPL','1d',pd.Timestamp('2025-01-02'),cutoff)
    assert fetched and result.iloc[-1]['close']==99


def test_raw_backtest_history_needs_no_candle_database(monkeypatch):
    from app.services.strategy_v2 import equity_data
    from app.utils import db

    monkeypatch.setattr(db, 'get_db_connection', lambda: pytest.fail('Price history must use the provider'))
    monkeypatch.setattr(equity_data, '_equity_cache', SimpleNamespace(get=lambda _: None, put=lambda *a: None))
    fetched = []

    def provider(*args, **kwargs):
        fetched.append(args)
        return sample()

    monkeypatch.setattr(equity_data, '_fetch_raw_frame', provider)
    result = equity_data.load_backtest_frame('USStock', 'AAPL', '1d', '2025-01-02', '2025-01-03')
    assert len(fetched) == 1
    assert list(result['close']) == [11., 12.]


@integration
def test_fundamental_schedule_does_not_add_unstored_companies(monkeypatch):
    from app.services import fundamental_sync as sync
    from app.services.fundamental_data import FundamentalDataService
    stored='GOV'+uuid.uuid4().hex[:8].upper()
    new='NEW'+uuid.uuid4().hex[:8].upper()
    uid=sync.query('INSERT INTO qd_users(username,password_hash) VALUES(%s,%s) RETURNING id',('gov-'+uuid.uuid4().hex,'!'))['id']
    monkeypatch.setattr(sync,'scope_members',lambda *a:[dict(market='USStock',symbol=s) for s in [stored,new]])
    try:
        FundamentalDataService.upsert(dict(market='USStock',symbol=stored,period_end='2025-01-01',available_at='2025-02-01',source='test',revenue=10))
        job=sync.start_job(uid,market='USStock',mode='current',incremental=False,stored_only=True)
        items=sync.query('SELECT symbol FROM qd_fundamental_sync_items WHERE job_id=%s',(job['job_id'],),True)
        assert [r['symbol'] for r in items]==[stored]
        assert sync.start_job(uid,market='HKStock',stored_only=True)['empty']
    finally:
        sync.query('DELETE FROM qd_fundamental_sync_jobs WHERE user_id=%s',(uid,))
        sync.query('DELETE FROM qd_users WHERE id=%s',(uid,))
        sync.query("DELETE FROM qd_fundamental_revisions WHERE payload->>'symbol'=%s",(stored,))
        sync.query('DELETE FROM qd_fundamental_snapshots WHERE symbol=%s',(stored,))


def test_supplemental_statement_facts_keep_period_and_missingness():
    from app.services.fundamental_data import _statement_observation,FUNDAMENTAL_FIELDS
    periods=pd.to_datetime(['2025-03-31','2025-06-30'])
    frame=pd.DataFrame({periods[0]:[100.,None,float('inf')],periods[1]:[200.,20.,30.]},
                       index=['Total Assets','Diluted EPS','Operating Income'])
    assert _statement_observation(frame,periods[0])=={'Total Assets':100.,'Diluted EPS':None,'Operating Income':None}
    assert _statement_observation(frame,pd.Timestamp('2024-12-31'))=={}
    assert _statement_observation(None,periods[0])=={}
    assert 'Total Assets' not in FUNDAMENTAL_FIELDS
