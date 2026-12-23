"""Loopback-only acceptance for the production gthread server and native HTTP client."""
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import pytest


pytestmark = pytest.mark.skipif(
    os.name != "posix" or os.environ.get("QD_IMAGE_SMOKE") != "1",
    reason="opt-in Linux production-image acceptance",
)


@pytest.fixture
def server(tmp_path):
    import requests

    (tmp_path / "acceptance_app.py").write_text('''
import os
import time
from flask import Flask, Response, request
app = Flask(__name__)

@app.get('/health')
def health():
    return {'status': 'ok', 'pid': os.getpid()}

@app.post('/echo')
def echo():
    return Response(request.get_data(), mimetype='application/octet-stream')

@app.get('/stream')
def stream():
    def chunks():
        yield 'data: started\\n\\n'
        time.sleep(0.3)
        yield 'data: finished\\n\\n'
    return Response(chunks(), mimetype='text/event-stream')
''', encoding="utf-8")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(64)
    port = listener.getsockname()[1]
    env = {**os.environ, "GUNICORN_WORKERS": "1", "GUNICORN_THREADS": "4",
           "GUNICORN_MAX_REQUESTS": "8", "GUNICORN_MAX_REQUESTS_JITTER": "0"}
    config = Path(__file__).resolve().parents[1] / "gunicorn_config.py"
    with (tmp_path / "gunicorn.log").open("w+") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "gunicorn", "-c", str(config),
             "--bind", f"fd://{listener.fileno()}", "acceptance_app:app"],
            cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT,
            pass_fds=(listener.fileno(),),
        )
        listener.close()
        url = f"http://127.0.0.1:{port}"
        try:
            with requests.Session() as client:
                client.trust_env = False
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        if client.get(url + "/health", timeout=0.5).status_code == 200:
                            break
                    except requests.RequestException:
                        pass
                    if process.poll() is not None:
                        break
                    time.sleep(0.05)
                else:
                    pytest.fail("Gunicorn did not become ready")
            assert process.poll() is None
            yield url, process
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            log.seek(0)
            output = log.read()
            assert process.returncode == 0, output
            assert "WORKER TIMEOUT" not in output


def test_native_curl_keepalive_survives_gthread_worker_rotation(server):
    from curl_cffi import requests

    url, _ = server
    with requests.Session(impersonate="chrome", trust_env=False) as client:
        pids = set()
        for _ in range(32):
            response = client.get(url + "/health", timeout=5)
            assert response.status_code == 200
            assert response.json()["status"] == "ok"
            pids.add(response.json()["pid"])
    assert len(pids) >= 3


def test_gthread_accepts_large_post_and_head_on_keepalive(server):
    import requests

    url, _ = server
    with requests.Session() as client:
        client.trust_env = False
        content = b"native-http-regression\x00" * 8192
        response = client.post(url + "/echo", data=content, timeout=5)
        assert response.status_code == 200 and response.content == content
        response = client.head(url + "/health", timeout=5)
        assert response.status_code == 200 and response.content == b""
        assert client.get(url + "/health", timeout=5).json()["status"] == "ok"


def test_gthread_finishes_stream_during_graceful_shutdown(server):
    import requests

    url, process = server
    with requests.Session() as client:
        client.trust_env = False
        with client.get(url + "/stream", stream=True, timeout=5) as response:
            lines = response.iter_lines(chunk_size=1)
            assert next(lines) == b"data: started"
            process.send_signal(signal.SIGTERM)
            assert b"data: finished" in list(lines)
    assert process.wait(timeout=10) == 0
