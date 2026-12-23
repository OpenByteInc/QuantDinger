"""Translate CLI arguments into typed Agent Gateway requests."""
from __future__ import annotations

import argparse
import sys
import time
import uuid

from .commands import identifier
from .gateway import Failure, Gateway, strict_json


def read_file(filename, *, as_json=False):
    limit = 2 * 1024 * 1024 if as_json else 512 * 1024
    try:
        if filename == "-":
            raw = sys.stdin.buffer.read(limit + 1)
        else:
            with open(filename, "rb") as stream:
                raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise Failure(f"Input exceeds {limit // 1024} KiB.")
        text = raw.decode("utf-8-sig")
        if not text.strip():
            raise Failure("Input file is empty.")
        if not as_json:
            return text
        obj = strict_json(text)
        if not isinstance(obj, dict):
            raise Failure("Expected a JSON object.")
        return obj
    except OSError:
        raise Failure("Cannot open the input file. Check the path and read permissions.") from None
    except (ValueError, RecursionError):
        raise Failure("Invalid UTF-8 or JSON input. Use unique object keys and finite numbers.") from None


def without_nulls(values):
    return {key: value for key, value in values.items() if value is not None}


def get_data(api, args, path):
    params = without_nulls({
        k: v for k, v in vars(args).items()
        if k not in {"command", "method", "path", "json", "result_id"} and "{" + k + "}" not in args.path
    })
    if args.command == "account balance":
        if args.market and not args.symbol:
            raise Failure("--market requires --symbol.")
        if args.page and args.page > 10000:
            raise Failure("--page must be between 1 and 10000.")
    if args.command in ("market price", "market kline") and not args.market:
        if not args.symbol.upper().endswith("/USDT"):
            raise Failure("Specify --market for this symbol.")
        params["market"] = "Crypto"
    if args.command == "backtest compare":
        if not 2 <= len(args.run_ids) <= 20 or len(set(args.run_ids)) != len(args.run_ids):
            raise Failure("Pass 2-20 distinct run IDs.")
        if args.baseline_id and args.baseline_id not in args.run_ids:
            raise Failure("--baseline-id must be one of the compared runs.")
        params["run_ids"] = ",".join(map(str, args.run_ids))
    data = api.request(path, params=params)
    if path == "/runtime/overview" and params.get("view"):
        if not isinstance(data, dict) or data.get("view") != params["view"]:
            raise Failure("Gateway did not return the requested snapshot view. Check 'qd capabilities'.", 3)
        if args.command == "account balance" and (args.symbol or args.page):
            assets = data.get("assets")
            if not isinstance(assets, dict):
                raise Failure("Gateway did not return the asset snapshot.", 3)
            if assets.get("status") in ("pending", "not_initialized") and not assets.get("items"):
                return data
            expected = {k: params[k] for k in ("symbol", "market") if k in params}
            if expected and assets.get("filter") != expected:
                raise Failure("Gateway did not confirm the requested holding filter. Check the backend version.", 3)
            if args.page and assets.get("page") != args.page:
                raise Failure("Gateway did not confirm the requested page.", 3)
    if path == "/portfolio/positions" and params.get("view") and not isinstance(data, dict):
        raise Failure("Gateway did not return a portfolio overview.", 3)
    if args.command == "strategy command" and isinstance(data, dict) and data.get("success") is False:
        raise Failure("Strategy command failed or was skipped.", 4, result=data)
    return data


def wait_job(api, job_id, timeout):
    try:
        identifier(job_id)
    except (TypeError, argparse.ArgumentTypeError):
        raise Failure("Invalid job receipt. Check 'qd job list' before resubmitting.", 3) from None
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            row = api.request(f"/jobs/{job_id}/result", params={"section": "summary"}, timeout=remaining)
        except Failure as exc:
            exc.details["job_id"] = job_id
            raise
        if not isinstance(row, dict) or row.get("job_id") != job_id:
            raise Failure("Unexpected job response.", 3, job_id=job_id)
        state = row.get("status")
        if state == "succeeded":
            return row
        if state in ("failed", "cancelled"):
            raise Failure(f"Job {state}.", 4, job_id=job_id, reason=str(row.get("error") or "")[:400])
        if state not in ("queued", "running"):
            raise Failure("Unrecognized job status.", 3, job_id=job_id)
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise Failure("Polling timed out. The job was not cancelled.", 4, job_id=job_id)


def source_payload(args):
    return {"code": read_file(args.file)} if args.file else {"sourceId": args.source}


def params_file(args):
    if args.params == "-" and args.file == "-":
        raise Failure("Only one input may read from stdin.")
    return read_file(args.params, as_json=True) if args.params else None


def create_strategy(api, args):
    live = args.mode == "live"
    if live != bool(args.credential_id):
        raise Failure("--mode live requires --credential-id. Local simulation takes no broker credential.")
    body = without_nulls({
        "name": args.name, "initialCapital": args.capital, "executionMode": "live" if live else "signal",
        "credentialId": args.credential_id, "directionMode": args.direction_mode, "params": params_file(args),
    })
    if args.leverage:
        body.update(leverage=args.leverage, leverageEnabled=args.leverage > 1)
    source_id = args.source
    if args.file:
        source = api.request("/strategy-sources", body={"name": args.name, **source_payload(args)}, key=args.key)
        source_id = source.get("id") if isinstance(source, dict) else None
        if type(source_id) is not int or source_id <= 0:
            raise Failure("Invalid saved source receipt. Inspect 'qd source list'.", 3)
    body["sourceId"] = source_id
    try:
        result = api.request("/strategies", body=body, key=args.key)
        if not isinstance(result, dict) or not result.get("strategy_id"):
            raise Failure("Invalid deployment receipt. Inspect 'qd strategy list'.", 3)
        return {**result, "source_id": source_id}
    except Failure as exc:
        if args.file:
            exc.details["saved_source_id"] = source_id
        raise


def backtest_payload(api, args):
    if args.start > args.end:
        raise Failure("--end cannot precede --start.")
    if args.version_id and not args.source:
        raise Failure("--version-id requires --source.")
    body = {"startDate": args.start, "endDate": args.end}
    params = params_file(args)
    if args.strategy:
        row = api.request(f"/strategies/{args.strategy}")
        config = row.get("trading_config") if isinstance(row, dict) else None
        if not isinstance(config, dict) or not config.get("script_source_id") or not config.get("script_source_version_id"):
            raise Failure("Deployment lacks a pinned source. Specify --source and --version-id explicitly.", 3)
        body.update(sourceId=config["script_source_id"], versionId=config["script_source_version_id"],
                    initialCapital=config.get("initial_capital") or row.get("initial_capital"),
                    params=config.get("params") or {}, leverageEnabled=config.get("leverage_enabled"),
                    leverage=config.get("leverage"))
    else:
        body.update(source_payload(args), versionId=args.version_id)
    body.update(without_nulls({"initialCapital": args.capital, "params": params, "commission": args.commission,
                               "slippage": args.slippage}))
    return without_nulls(body)


def submit_order(api, args):
    paper = args.command == "paper order"
    body = {"symbol": args.symbol, "market": args.market, "side": args.side, "qty": args.qty,
            "order_type": "limit" if args.limit_price else "market", "limit_price": args.limit_price}
    if not paper:
        if args.market_type == "spot" and (args.margin_mode or (args.leverage or 1) > 1):
            raise Failure("Margin and leverage require --market-type swap.")
        for field in ("credential_id", "market_type", "leverage", "margin_mode", "tp_price", "sl_price"):
            body[field] = getattr(args, field)
    identity = api.request("/whoami")
    if not isinstance(identity, dict) or identity.get("paper_only") is not paper:
        raise Failure("Token paper_only setting does not match the requested order mode. Nothing submitted.", 3)
    response = api.request(args.path, body=without_nulls(body), key=args.key)
    result = response.get("previous") if isinstance(response, dict) and response.get("duplicate") else response
    if not isinstance(result, dict) or result.get("paper") is not paper or not result.get("status"):
        raise Failure("Unexpected order receipt. Verify the order before retrying.", 3)
    if result["status"] in ("failed", "rejected", "cancelled", "canceled") or result.get("protection_error"):
        raise Failure("Order or protection failed. Verify the recorded order before retrying.", 4, order=result)
    return response


def post_data(api, args, path):
    command = args.command
    if command == "strategy create":
        return create_strategy(api, args)
    if command in ("trade order", "paper order"):
        return submit_order(api, args)
    if command == "strategy start":
        live = args.mode == "live"
        if live != args.confirm_live:
            raise Failure("Use --confirm-live together with --mode live.")
        body = {"mode": "live", "confirm_live_trading": True} if live else {"mode": "signal"}
    elif command in ("strategy stop", "job cancel"):
        body = {}
    elif command == "source compile":
        body = source_payload(args)
    elif command in ("source save", "indicator save"):
        body = {"name": args.name, "code": read_file(args.file)}
    elif command == "indicator validate":
        body = {"code": read_file(args.file)}
    elif command == "factor validate":
        body = {"expression": args.expression}
    elif command == "backtest run":
        body = backtest_payload(api, args)
    elif command in ("backtest batch", "factor study", "factor benchmark"):
        body = read_file(args.file, as_json=True)
    else:
        raise Failure("Unsupported operation.")
    result = api.request(path, body=body, key=getattr(args, "key", None))
    if isinstance(result, dict) and (result.get("success") is False or result.get("valid") is False):
        raise Failure("Operation failed.", 4, result=result)
    if command in ("strategy start", "strategy stop"):
        states = ("running", "starting") if command == "strategy start" else ("stopped", "stopping")
        if not isinstance(result, dict) or result.get("status") not in states or result.get("strategy_id") != args.strategy_id:
            raise Failure("Unexpected strategy receipt. Verify the deployment before retrying.", 3)
    if getattr(args, "wait", False):
        return wait_job(api, result.get("job_id") if isinstance(result, dict) else None, args.timeout)
    return result


def execute(args):
    if args.command == "key":
        return str(uuid.uuid4())
    if args.command in ("backtest result", "factor result"):
        if bool(args.result_id) == bool(args.run_id):
            raise Failure("Specify one result ID, either positionally or with --id.")
        args.run_id = args.run_id or args.result_id
    api = Gateway(public=args.command == "health")
    if args.command == "job wait":
        return wait_job(api, args.job_id, args.timeout)
    path = args.path.format(**vars(args))
    if args.method == "GET":
        return get_data(api, args, path)
    return post_data(api, args, path)
