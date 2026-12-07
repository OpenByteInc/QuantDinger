"""Exercise installed native dependencies in the candidate production image.

Opt in with QD_IMAGE_SMOKE=1. No broker credentials or external network required.
"""
import asyncio
import importlib
import io
import os
from pathlib import Path
import ssl
import sqlite3

import pytest


pytestmark = pytest.mark.skipif(
    os.environ.get("QD_IMAGE_SMOKE") != "1", reason="production-image smoke only"
)


def test_debian13_python312_and_tls_trust_store():
    import sys

    assert sys.version_info[:2] == (3, 12)
    assert 'VERSION_ID="13"' in Path('/etc/os-release').read_text()
    assert ssl.create_default_context().cert_store_stats()['x509_ca'] > 0
    assert sqlite3.sqlite_version_info >= (3, 42, 0)
    with sqlite3.connect(':memory:') as connection:
        assert connection.execute('select 1 + 1').fetchone() == (2,)


def test_talib_numpy_pandas_native_calculation():
    import numpy as np
    import pandas as pd
    import talib

    close = np.arange(1.0, 101.0)
    np.testing.assert_allclose(talib.SMA(close, timeperiod=5)[4:], close[4:] - 2)
    np.testing.assert_allclose(talib.RSI(close, timeperiod=14)[14:], 100)
    np.testing.assert_allclose(talib.ATR(close + 1, close - 1, close, timeperiod=14)[14:], 2)
    np.testing.assert_allclose(pd.Series(close).rolling(5).mean().to_numpy()[4:], talib.SMA(close, 5)[4:])


def test_native_crypto_and_javascript_engine():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from py_mini_racer import py_mini_racer
    import bcrypt

    cipher = AESGCM(AESGCM.generate_key(bit_length=128))
    nonce = b'0123456789ab'
    encrypted = cipher.encrypt(nonce, b'isolated-smoke', b'context')
    assert cipher.decrypt(nonce, encrypted, b'context') == b'isolated-smoke'
    password = b'test-only-not-a-real-account'
    assert bcrypt.checkpw(password, bcrypt.hashpw(password, bcrypt.gensalt(rounds=4)))
    runtime = py_mini_racer.MiniRacer()
    assert runtime.eval('[1,2,3].reduce((a,b)=>a+b,0)') == 6


@pytest.mark.parametrize('module', [
    'psycopg2', 'confluent_kafka', 'curl_cffi', 'alpaca', 'tigeropen',
    'ib_insync', 'stomp', 'delorean', 'app.celery_app', 'app.workers.trading',
    'app.services.live_trading.factory', 'app.services.strategy_v2.service',
])
def test_installed_broker_and_worker_imports(module):
    asyncio.set_event_loop(asyncio.new_event_loop())
    try:
        assert importlib.import_module(module) is not None
    finally:
        asyncio.get_event_loop().close()
        asyncio.set_event_loop(None)


def test_report_image_and_spreadsheet_round_trips():
    from PIL import Image
    from reportlab.pdfgen import canvas
    from pypdf import PdfReader
    from openpyxl import Workbook, load_workbook

    raster = io.BytesIO()
    Image.new('RGB', (12, 8), 'white').save(raster, format='PNG')
    raster.seek(0)
    assert Image.open(raster).size == (12, 8)
    pdf = io.BytesIO()
    report = canvas.Canvas(pdf)
    report.drawString(20, 20, 'runtime acceptance')
    report.save()
    pdf.seek(0)
    assert 'runtime acceptance' in PdfReader(pdf).pages[0].extract_text()
    workbook = Workbook()
    workbook.active.append(['value', 12.5])
    sheet = io.BytesIO()
    workbook.save(sheet)
    sheet.seek(0)
    assert load_workbook(sheet).active['B1'].value == 12.5


def test_installed_ai_sdk_and_graph_execute_offline(monkeypatch):
    monkeypatch.setenv('LITELLM_LOCAL_MODEL_COST_MAP', 'True')
    import litellm
    import filelock
    from langgraph.graph import StateGraph, START, END

    reply = litellm.completion(
        model='openai/gpt-4o-mini', messages=[{'role': 'user', 'content': 'test'}],
        mock_response='acceptance-ok',
    )
    assert reply.choices[0].message.content == 'acceptance-ok'
    with filelock.FileLock('/tmp/qd-runtime-smoke.lock'):
        graph = StateGraph(dict)
        graph.add_node('check', lambda state: {'status': 'ok'})
        graph.add_edge(START, 'check')
        graph.add_edge('check', END)
        assert graph.compile().invoke({}) == {'status': 'ok'}
