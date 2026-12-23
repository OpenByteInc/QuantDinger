"""Tests for expanded financial facts and bounded background synchronization."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import pandas as pd
import pytest
from app.services.fundamental_fields import statement_values
from app.services.fundamental_data import normalize_stored_observation, FundamentalDataService
from app.services.factors import compute_factor, FactorError


def test_statement_missingness_and_currency():
    facts={'currency':'CNY','balance_sheet':{'Total Assets':100,'Inventory':float('inf')},'income_statement':{'Diluted EPS':2}}
    values=statement_values(facts,native=True,fx=1.1)
    assert values['total_assets']==pytest.approx(110)
    assert values['earnings_per_share']==pytest.approx(2.2)
    assert values['inventory'] is None and values['gross_profit'] is None
    row=dict(currency='HKD',metadata_json={'providerStatements':facts})
    assert normalize_stored_observation(row)['total_assets'] is None
    row['metadata_json'].update(currencyConversion='financial_to_quote',financialToQuoteFxRate=1.1)
    assert normalize_stored_observation(row)['total_assets']==pytest.approx(110)
    row['total_assets']=120
    assert normalize_stored_observation(row)['total_assets']==120
    assert statement_values({'income_statement': []})['gross_profit'] is None


def test_current_facts_do_not_mix_periods_or_ttm(monkeypatch):
    service = FundamentalDataService()
    monkeypatch.setattr(service, 'upsert', lambda payload: None)
    raw = dict(market_cap=1000, revenue=400, net_income=80, shareholder_equity=200,
               financial_statements={'latest_report': {
                   'period_end': '2026-06-30', 'period_type': 'reported_interim', 'currency': 'HKD',
                   'income_statement': {'period_end': '2026-06-30', 'gross_profit': 20},
                   'balance_sheet': {'period_end': '2025-12-31', 'total_assets': 500, 'total_equity': 200},
                   'cash_flow': {'period_end': '2025-12-31', 'operating_cash_flow': 50}}})
    result = service.persist_analysis_payload(market='HKStock', symbol='00700.HK', raw=raw)
    assert result['frequency'] == 'reported_interim'
    assert result['gross_profit'] == 20
    assert all(result[field] is None for field in ('revenue', 'net_income', 'total_assets', 'shareholder_equity', 'operating_cash_flow'))


def test_expanded_fields_work_in_custom_formulas():
    from app.services.custom_factors import analyze_custom_factor, compute_custom_factor
    expression = 'current_assets / current_liabilities + earnings_per_share + factor("earnings_per_share")'
    assert set(analyze_custom_factor(expression).required_fields) == {'current_assets', 'current_liabilities', 'earnings_per_share'}
    frame = pd.DataFrame(dict(current_assets=[20.], current_liabilities=[10.], earnings_per_share=[3.]))
    assert compute_custom_factor({'expression': expression}, frame) == 8


@pytest.mark.parametrize('name,numerator,denominator',[
 ('return_on_assets','net_income','total_assets'),('gross_margin','gross_profit','revenue'),
 ('operating_margin','operating_income','revenue'),('net_margin','net_income','revenue'),
 ('current_ratio','current_assets','current_liabilities'),('cash_ratio','cash_and_equivalents','current_liabilities'),
 ('liabilities_to_assets','total_liabilities','total_assets'),('asset_turnover','revenue','total_assets'),
 ('operating_cash_flow_yield','operating_cash_flow','market_cap'),('sales_yield','revenue','market_cap')])
def test_factor_math_and_missingness(name,numerator,denominator):
    frame=pd.DataFrame({numerator:[10.],denominator:[100.]})
    assert compute_factor(name,frame)==pytest.approx(.1)
    with pytest.raises(FactorError):
        compute_factor(name,frame.drop(columns=denominator))


def test_facts_respect_publication_date(monkeypatch):
    monkeypatch.setattr(FundamentalDataService,'_load_rows',staticmethod(lambda *a:[dict(period_end='2025-03-31',available_at='2025-05-01',current_assets=20,current_liabilities=10)]))
    frame=pd.DataFrame({'close':[100.,101.]},index=pd.to_datetime(['2025-04-30','2025-05-01']))
    result=FundamentalDataService().enrich_frame(market='USStock',symbol='AAPL',frame=frame)
    assert pd.isna(result.iloc[0].current_assets)
    assert compute_factor('current_ratio',result)==2


@pytest.mark.skipif('qd_governance_test_' not in os.getenv('DATABASE_URL',''),reason='Isolated database only')
def test_distributed_batch_lease_and_cooldown():
    from app.services.market.provider_gate import acquire_batch,release_batch,defer,query
    query("DELETE FROM qd_market_provider_gates WHERE provider='equity_bulk'")
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens=list(pool.map(lambda _:acquire_batch(),range(2)))
        assert sum(bool(t) for t in tokens)==1
        release_batch('wrong-token')
        assert acquire_batch() is None
        release_batch(next(t for t in tokens if t))
        token=acquire_batch()
        assert token
        defer()
        release_batch(token)
        assert acquire_batch() is None
    finally:
        query("DELETE FROM qd_market_provider_gates WHERE provider='equity_bulk'")
