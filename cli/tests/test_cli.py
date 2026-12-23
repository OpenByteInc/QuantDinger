"""CLI contract checks and local, offline HTTP round trips."""
import contextlib
import io
import json
import os
import re
import shlex
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from quantdinger_cli.__main__ import main
from quantdinger_cli.actions import wait_job
from quantdinger_cli.commands import build_tree
from quantdinger_cli.gateway import Failure, Gateway, PREFIX, strict_json

TOKEN = "qd_agent_LOCAL_TEST"
ROOT = Path(__file__).resolve().parents[2]


def call(command):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(shlex.split(command) + ["--json"])
    output, error = stdout.getvalue(), stderr.getvalue()
    assert not (output and error)
    assert TOKEN not in output + error
    return code, json.loads(error or output)


class CliTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, QUANTDINGER_BASE_URL="http://127.0.0.1:1", QUANTDINGER_AGENT_TOKEN=TOKEN)
        env.start()
        self.addCleanup(env.stop)
        requests = patch.object(Gateway, "request")
        self.request = requests.start()
        self.addCleanup(requests.stop)

    @unittest.skipIf((Path(__file__).resolve().parents[1] / "PKG-INFO").is_file(),
                     "The API contract is only available in the full repository")
    def test_every_command_targets_a_documented_operation(self):
        def normalized(s):
            return re.sub(r"\{[^}]+\}", "{}", s)
        spec = json.loads((ROOT / "docs/agent/agent-openapi.json").read_text(encoding="utf-8"))
        paths = {normalized(path): value for path, value in spec["paths"].items()}
        for name, (method, path) in build_tree().routes.items():
            with self.subTest(command=name):
                self.assertIn(method.lower(), paths[normalized(PREFIX + path)])

    def test_key_offline(self):
        with patch.dict(os.environ, clear=True):
            self.assertEqual(call("key")[0], 0)
        self.request.assert_not_called()

    def test_view_and_path_parameters(self):
        self.request.return_value = {"view": "assets"}
        self.assertEqual(call("account balance --scope live")[0], 0)
        self.request.assert_called_with("/runtime/overview", params={"view": "assets", "scope": "live"})
        self.assertEqual(call("strategy status 2")[0], 3)
        self.assertEqual(call("backtest result --id 8")[0], 0)
        self.request.assert_called_with("/backtest/runs/8", params={"section": "summary"})
        self.assertEqual(call("backtest result 8 --id 9")[0], 2)
        self.assertEqual(call("market kline BTC/USDT --interval 1h")[0], 0)
        self.request.assert_called_with("/klines", params={"market": "Crypto", "symbol": "BTC/USDT", "timeframe": "1h"})

    def test_filtered_balance_needs_snapshot_evidence(self):
        command = "account balance --scope paper --symbol BTC/USDT --market Crypto --page 2"
        filters = {"symbol": "BTC/USDT", "market": "Crypto"}
        reply = {"view": "assets", "assets": {"filter": filters, "page": 2, "items": []}}
        self.request.return_value = reply
        self.assertEqual(call(command), (0, reply))
        self.request.assert_called_once_with("/runtime/overview", params={
            "view": "assets", "scope": "paper", **filters, "page": 2})
        for assets in (None, {"items": ["unrelated"]}, {"status": "pending", "items": ["unrelated"]},
                       {"filter": filters, "page": 1}, {"filter": {"symbol": "BTC/USDT"}, "page": 2}):
            self.request.return_value = {"view": "assets", "assets": assets}
            code, error = call(command)
            self.assertEqual(code, 3)
            self.assertNotIn("unrelated", str(error))
        for status in ("pending", "not_initialized"):
            self.request.return_value = {"view": "assets", "assets": {"status": status}}
            self.assertEqual(call(command), (0, self.request.return_value))

    def test_invalid_inputs_never_send(self):
        for command in ("account balance --market USStock", "account balance --page 0", "account balance --page 10001",
                        "job get ../secrets", "strategy get 0", "strategy stop 2 --confirm",
                        "strategy start 2 --mode live --key demo", "strategy start 2 --mode paper --confirm-live --key k",
                        "strategy create --source 1 --mode live --name test --capital 5 --key k",
                        "backtest compare 3 3", "paper order A --market Crypto --qty nan --side buy --confirm --key k",
                        "trade order A --market Crypto --market-type spot --qty 3 --side buy --credential-id 1 --key k"):
            with self.subTest(command=command):
                self.assertEqual(call(command)[0], 2)
        self.request.assert_not_called()

    def test_strategy_starts_preserve_pending_status(self):
        self.request.return_value = {"strategy_id": 7, "status": "starting", "command_id": 5}
        self.assertEqual(call("strategy start 7 --mode live --confirm-live --key k")[1]["status"], "starting")
        self.request.assert_called_once_with("/strategies/7/start", body={"mode": "live", "confirm_live_trading": True}, key="k")
        call("strategy start 7 --mode paper --key second")
        self.request.assert_called_with("/strategies/7/start", body={"mode": "signal"}, key="second")

    def test_unexpected_start_receipt_is_not_a_success(self):
        self.request.return_value = {"strategy_id": 9, "status": "running"}
        self.assertEqual(call("strategy start 2 --mode paper --key a")[0], 3)
        self.request.return_value = {"strategy_id": 2, "status": "skipped"}
        self.assertEqual(call("strategy start 2 --mode paper --key b")[0], 3)

    def test_saved_source_survives_deployment_failure(self):
        self.request.side_effect = [{"id": 123}, Failure("invalid deployment", 3)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "source.py"
            path.write_text("pass", encoding="utf-8-sig")
            code, error = call(f'strategy create --file "{path.as_posix()}" --capital 50 --name Test --key once')
        self.assertEqual((code, error["saved_source_id"]), (3, 123))
        self.assertEqual(self.request.call_args_list[0].kwargs["body"]["code"], "pass")
        self.assertEqual(self.request.call_args_list[1].kwargs["body"]["sourceId"], 123)

    def test_pinned_backtest_wait(self):
        self.request.side_effect = [
            {"trading_config": {"script_source_id": 3, "script_source_version_id": 5, "params": {"n": 1}}},
            {"job_id": "abc", "status": "queued"},
            {"job_id": "abc", "status": "succeeded", "result": {"runId": 7}},
        ]
        code, row = call("backtest run --strategy 1 --start 2026-01-01 --end 2026-01-05 --commission 0 --wait --key test")
        self.assertEqual((code, row["result"]["runId"]), (0, 7))
        body = self.request.call_args_list[1].kwargs["body"]
        self.assertEqual((body["sourceId"], body["versionId"], body["commission"], body["params"]), (3, 5, 0, {"n": 1}))

    def test_missing_version_and_terminal_failure(self):
        self.request.return_value = {"trading_config": {"script_source_id": 3}}
        self.assertEqual(call("backtest run --strategy 3 --start 2026-01-02 --end 2026-02-02 --key a")[0], 3)
        self.request.assert_called_once()
        self.request.return_value = {"job_id": "j", "status": "failed", "error": "failed"}
        self.assertEqual(call("job wait j")[0], 4)
        self.request.return_value = {"job_id": "other", "status": "succeeded"}
        self.assertEqual(call("job wait j")[0], 3)

    def test_wait_deadline_and_job_id(self):
        api = Mock()
        with patch("quantdinger_cli.actions.time.monotonic", side_effect=[0, 11]):
            with self.assertRaises(Failure) as caught:
                wait_job(api, "abc", 10)
        self.assertEqual(caught.exception.exit_code, 4)
        self.assertEqual(caught.exception.details["job_id"], "abc")
        with self.assertRaises(Failure):
            wait_job(api, "../unexpected", 10)
        api.request.assert_not_called()

    def test_order_identity_and_rejection(self):
        cmd = "paper order AAPL --market USStock --side buy --qty 1 --key paper --confirm"
        self.request.return_value = {"paper_only": False}
        self.assertEqual(call(cmd)[0], 3)
        self.request.assert_called_once_with("/whoami")
        self.request.side_effect = [{"paper_only": True}, {"paper": True, "status": "rejected"}]
        self.assertEqual(call(cmd)[0], 4)
        self.request.side_effect = [{"paper_only": False}, {"paper": False, "status": "submitted"}]
        self.assertEqual(call("trade order BTC/USDT --market Crypto --market-type spot --side buy --qty 1 "
                              "--key live --credential-id 7 --confirm-live")[0], 0)
        self.assertEqual(self.request.call_args.kwargs["body"]["credential_id"], 7)

    def test_secret_filter_and_strict_input(self):
        self.request.return_value = {"nested": {"api_key": "sample", "description": TOKEN}}
        self.assertEqual(call("whoami")[1]["nested"], {"api_key": "***", "description": "***"})
        for raw in ('{"k": 1, "k": 2}', '{"n": NaN}', '{"n": 1e500}'):
            with self.assertRaises(ValueError):
                strict_json(raw)
        for origin in ("http://remote.invalid", "https://u:p@server", "https://server/path", "http://localhost:0"):
            with patch.dict(os.environ, QUANTDINGER_BASE_URL=origin):
                with self.assertRaises(Failure):
                    Gateway()


class TransportTests(unittest.TestCase):
    def test_cli_over_http(self):
        requests = []
        responses = [
            (200, {"service": "quantdinger-agent-gateway", "status": "ok"}),
            (200, {"code": 0, "data": [1]}), (202, {"code": 0, "data": {"strategy_id": 9, "status": "starting"}}),
            (302, {}), (200, {"data": 123}), (403, {"code": 403, "message": "Denied"}),
        ]

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers, self.rfile.read(int(self.headers.get("Content-Length", 0)))))
                status, body = responses.pop(0)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/redirect")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            do_POST = do_GET

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.dict(os.environ, QUANTDINGER_BASE_URL=f"http://127.0.0.1:{server.server_port}",
                                QUANTDINGER_AGENT_TOKEN=TOKEN):
                    self.assertEqual(call("health")[0], 0)
                    self.assertEqual(call("market price BTC/USDT --market Crypto"), (0, [1]))
                    self.assertEqual(call("strategy start 9 --mode signal --key abc")[0], 0)
                    for _ in range(3):
                        self.assertEqual(call("whoami")[0], 3)
            finally:
                server.shutdown()
                thread.join()
        self.assertNotIn("Authorization", requests[0][1])
        self.assertIn("BTC%2FUSDT", requests[1][0])
        self.assertEqual(requests[1][1]["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(requests[2][1]["Idempotency-Key"], "abc")
        self.assertEqual(json.loads(requests[2][2]), {"mode": "signal"})
        self.assertEqual(len(requests), 6)
