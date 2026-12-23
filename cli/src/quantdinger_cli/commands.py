"""The CLI command tree and the allowlist of Agent Gateway operations."""
from __future__ import annotations

import argparse
import math
import re
from datetime import date
from string import Formatter

from .gateway import Failure


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message):
        raise Failure(f"{self.prog}: {message}. See '{self.prog} --help'.")


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return number


def amount(value):
    number = float(value)
    if not 0 < number < math.inf:
        raise argparse.ArgumentTypeError("expected a finite positive number")
    return number


def rate(value):
    number = float(value)
    if not 0 <= number <= 1:
        raise argparse.ArgumentTypeError("expected a fraction from 0 to 1")
    return number


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,149}", value):
        raise argparse.ArgumentTypeError("invalid identifier")
    return value


def day(value):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD")
    return date.fromisoformat(value).isoformat()


def text(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("expected non-empty text")
    return value.strip()


def key(value):
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", value):
        raise argparse.ArgumentTypeError("use 1-120 letters, digits, dots, underscores, colons or hyphens")
    return value


def write_options(parser, confirmation=None):
    parser.add_argument("--key", "--idempotency-key", type=key, required=True,
                        help="Unique request key from 'qd key'. Reuse only for an identical retry.")
    if confirmation:
        parser.add_argument("--confirm", action="store_true", required=True, help=confirmation)


def wait_options(parser):
    parser.add_argument("--timeout", type=amount, default=300, help="Polling budget in seconds (default 300).")


def code_options(parser, *, deployment=False):
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--file", help="UTF-8 Python file or '-' for stdin.")
    inputs.add_argument("--source", type=positive, help="Saved source ID.")
    if deployment:
        inputs.add_argument("--strategy", type=positive, help="Use a deployment's pinned source version and parameters.")


def market_options(parser, *, venue=False):
    parser.add_argument("symbol", type=text)
    parser.add_argument("--market", type=text, required=not venue,
                        help="Market, e.g. Crypto or USStock. Quotes infer Crypto for /USDT pairs.")
    if venue:
        parser.add_argument("--exchange-id", type=text)
        parser.add_argument("--market-type", choices=("spot", "swap"))


class Tree:
    def __init__(self):
        self.root = Parser(prog="qd", description="QuantDinger Agent Gateway CLI",
                           epilog="Set QUANTDINGER_BASE_URL and QUANTDINGER_AGENT_TOKEN. "
                                  "Use 'qd health' without a token. Run 'qd GROUP --help' for commands.")
        self.root.add_argument("--version", action="version", version="qd " + version())
        self.root.add_argument("--json", action="store_true", help="Compact JSON output. Accepted at any level.")
        self.groups = {"": self.root.add_subparsers(required=True, metavar="COMMAND")}
        self.routes = {}

    def group(self, name, description):
        parser = self.groups[""].add_parser(name, help=description, description=description)
        self.groups[name] = parser.add_subparsers(required=True, metavar="COMMAND")

    def command(self, name, description, path=None, *, method="GET"):
        group, _, verb = name.rpartition(" ")
        parser = self.groups[group].add_parser(verb, help=description, description=description)
        parser.set_defaults(command=name, path=path, method=method)
        if path:
            self.routes[name] = (method, path)
            for _, field, _, _ in Formatter().parse(path):
                if field:
                    kind = identifier if field in ("market", "job_id", "factor_id") else positive
                    if field == "run_id" and verb == "result":
                        parser.add_argument("run_id", nargs="?", type=positive)
                        parser.add_argument("--id", dest="result_id", type=positive)
                    else:
                        parser.add_argument(field, type=kind)
        return parser


def version():
    from importlib.metadata import PackageNotFoundError, version as installed
    try:
        return installed("quantdinger-cli")
    except PackageNotFoundError:
        return "source"


def read_commands(tree):
    cmd = tree.command
    cmd("health", "Check the public Gateway endpoint.", "/health")
    cmd("whoami", "Show scopes, market restrictions and paper-only status.", "/whoami")
    cmd("capabilities", "Discover backend features and billing policies.", "/capabilities")
    cmd("key", "Generate a local idempotency key.")
    tree.group("account", "Broker accounts and saved asset balances.")
    cmd("account list", "List accessible broker accounts.", "/trading/accounts")
    balance = cmd("account balance", "Read the latest saved asset snapshot in USD.", "/runtime/overview")
    balance.set_defaults(view="assets")
    balance.add_argument(
        "--scope", choices=("live", "paper", "both"), default="both")
    balance.add_argument("--symbol", type=text, help="Filter holdings by symbol. Omits portfolio totals.")
    balance.add_argument("--market", type=text, help="Narrow --symbol to one market.")
    balance.add_argument("--page", type=positive, help="Position page starting at 1.")
    cmd("account snapshot", "Fetch broker positions and open orders.", "/trading/accounts/{credential_id}/snapshot")
    cmd("account positions", "Fetch positions by credential.", "/trading/accounts/{credential_id}/positions").add_argument(
        "--market-type", type=text)
    tree.group("portfolio", "Manual holdings and portfolio overview.")
    cmd("portfolio positions", "List manual positions or include the complete saved overview.", "/portfolio/positions").add_argument(
        "--overview", action="store_const", dest="view", const="overview")
    tree.group("market", "Quotes, candles and asset discovery.")
    cmd("market list", "List allowed markets.", "/markets")
    symbols = cmd("market search", "Search symbols within a market.", "/markets/{market}/symbols")
    symbols.add_argument("keyword", type=text)
    symbols.add_argument("--limit", type=positive)
    market_options(cmd("market price", "Read a quote.", "/price"), venue=True)
    bars = cmd("market kline", "Read OHLCV candles.", "/klines")
    market_options(bars, venue=True)
    bars.add_argument("--interval", "--timeframe", dest="timeframe", default="1D", type=text)
    bars.add_argument("--limit", type=positive, help="Up to 2000 candles.")
    bars.add_argument("--before-time", type=positive, help="Exclusive Unix timestamp in seconds.")
    fundamentals = cmd("market fundamentals", "Read stored fundamentals.", "/fundamentals")
    market_options(fundamentals)
    fundamentals.add_argument("--as-of", type=day)
    assets = cmd("market assets", "Find canonical assets.", "/research/assets")
    assets.add_argument("keyword", type=text)
    assets.add_argument("--market", required=True, type=text)
    assets.add_argument("--limit", type=positive)
    cmd("market asset", "Read venue capabilities.", "/assets/{asset_id}/capabilities").add_argument("--exchange-id")
    tree.group("runtime", "Inspect system, strategy and order snapshots.")
    cmd("runtime overview", "Read compact runtime counts.", "/runtime/overview")
    cmd("runtime system", "Read the current system snapshot.", "/runtime/overview").set_defaults(view="system")
    orders = cmd("runtime orders", "Read local order status.", "/runtime/overview")
    orders.set_defaults(view="orders")
    orders.add_argument("--source", choices=("strategy", "quick", "agent_paper"))
    orders.add_argument("--window", choices=("active", "recent"))
    orders.add_argument("--page", type=positive)
    tree.group("strategy", "Strategy API V2 deployments, positions and runtime state.")
    cmd("strategy list", "List deployments.", "/strategies").add_argument("--limit", type=positive)
    cmd("strategy get", "Read one deployment.", "/strategies/{strategy_id}")
    status = cmd("strategy status", "Read a deployment runtime snapshot.", "/runtime/overview")
    status.add_argument("strategy_id", type=positive)
    status.set_defaults(view="runtime")
    cmd("strategy command", "Check a start or stop command.", "/strategies/{strategy_id}/commands/{command_id}")
    logs = cmd("strategy logs", "Read recent strategy logs, newest first.", "/strategies/{strategy_id}/logs")
    logs.add_argument("--limit", type=positive)
    logs.add_argument("--after-id", type=nonnegative)
    cmd("strategy positions", "Read strategy positions.", "/trading/strategies/{strategy_id}/positions")
    for verb, resource in (("orders", "pending-orders"), ("trades", "trades")):
        p = cmd("strategy " + verb, "List strategy " + verb + ".", "/trading/strategies/{strategy_id}/" + resource)
        p.add_argument("--limit", type=positive)
        p.add_argument("--cursor", type=nonnegative)
    tree.group("source", "Strategy source library, templates and compilation.")
    cmd("source list", "List saved sources.", "/strategy-sources").add_argument("--limit", type=positive)
    cmd("source get", "Read a saved source.", "/strategy-sources/{source_id}")
    cmd("source versions", "List saved versions.", "/strategy-sources/{source_id}/versions")
    cmd("source contract", "Read the strategy authoring contract.", "/strategy-sources/authoring-contract")
    cmd("source templates", "List starter templates.", "/strategy-sources/templates").add_argument("--limit", type=positive)
    tree.group("indicator", "Chart indicator library and validation.")
    cmd("indicator list", "List indicators.", "/indicators").add_argument("--limit", type=positive)
    cmd("indicator get", "Read a saved indicator.", "/indicators/{indicator_id}")
    cmd("indicator contract", "Read the indicator authoring contract.", "/indicators/authoring-contract")
    tree.group("factor", "Factor catalog and research studies.")
    factors = cmd("factor list", "List research factors.", "/research/factors")
    factors.add_argument("--category")
    factors.add_argument("--factor-type")
    cmd("factor get", "Read factor metadata.", "/research/factors/{factor_id}")
    tree.group("universe", "Point-in-time research universes.")
    cmd("universe list", "List research universes.", "/research/universes")
    cmd("universe get", "Read universe metadata.", "/research/universes/{universe_id}")
    members = cmd("universe members", "List universe members.", "/research/universes/{universe_id}/members")
    members.add_argument("--as-of", type=day)
    members.add_argument("--limit", type=positive)
    members.add_argument("--cursor", type=nonnegative)
    tree.group("watchlist", "Read saved symbols.")
    watch = cmd("watchlist list", "Read the watchlist.", "/research/watchlist")
    watch.add_argument("--limit", type=positive)
    watch.add_argument("--cursor", type=nonnegative)
    tree.group("paper", "Agent paper orders only. No broker routing.")
    cmd("paper orders", "List recent Agent paper orders.", "/portfolio/paper-orders")
    tree.group("job", "Monitor, wait for and cancel research jobs.")
    jobs = cmd("job list", "List jobs.", "/jobs")
    jobs.add_argument("--kind")
    jobs.add_argument("--limit", type=positive)
    cmd("job get", "Read full job status.", "/jobs/{job_id}")
    wait_options(cmd("job wait", "Wait for a terminal state.", "/jobs/{job_id}/result"))
    tree.group("backtest", "Run Strategy API V2 backtests and read saved results.")
    for group, path in (("backtest", "/backtest/runs"), ("factor", "/research/factor-runs")):
        history = cmd(group + " history", "Read saved runs.", path)
        history.add_argument("--limit", type=positive)
        history.add_argument("--offset", type=nonnegative)
        if group == "backtest":
            for name in ("source-id", "strategy-id", "symbol", "market", "timeframe", "start-date", "end-date",
                         "created-from", "created-to"):
                kind = positive if name.endswith("-id") else day if "-" in name else text
                history.add_argument("--" + name, type=kind)
    for group, path in (("backtest", "/backtest/runs/{run_id}"), ("factor", "/research/factor-runs/{run_id}"),
                        ("job", "/jobs/{job_id}/result")):
        p = cmd(group + " result", "Read summary or a named result section.", path)
        p.add_argument("--section", type=text, default="summary")
        p.add_argument("--limit", type=positive)
        p.add_argument("--offset", type=nonnegative)
    cmd("backtest evidence", "Read frozen run evidence.", "/backtest/runs/{run_id}/evidence").add_argument(
        "--include-source", action="store_const", const="true")
    compare = cmd("backtest compare", "Compare 2-20 saved runs.", "/backtest/compare")
    compare.add_argument("run_ids", nargs="+", type=positive)
    compare.add_argument("--baseline-id", type=positive)
    compare.add_argument("--sort-by", choices=("return", "sharpe", "drawdown"))
    tree.group("billing", "AI model availability and usage.")
    cmd("billing models", "Read AI model rates.", "/billing/ai-models")
    usage = cmd("billing usage", "Read usage statement.", "/billing/ai-usage")
    usage.add_argument("--page", type=positive)
    usage.add_argument("--page-size", type=positive)


def build_tree():
    tree = Tree()
    read_commands(tree)

    def post(name, description, path):
        return tree.command(name, description, path, method="POST")

    compile_source = post("source compile", "Compile a strategy with the Gateway.", "/strategy-sources/compile")
    code_options(compile_source)
    write_options(compile_source)
    for group, path in (("source", "/strategy-sources"), ("indicator", "/indicators")):
        save = post(group + " save", "Save a new " + group + " from UTF-8 Python.", path)
        save.add_argument("--file", required=True)
        save.add_argument("--name", required=True, type=text)
        write_options(save)
    validate = post("indicator validate", "Validate indicator code.", "/indicators/validate")
    validate.add_argument("--file", required=True)
    factor = post("factor validate", "Validate a factor expression.", "/research/custom-factors/validate")
    factor.add_argument("expression", type=text)
    create = post("strategy create", "Create a stopped deployment. --file first saves a new source.", "/strategies")
    code_options(create)
    create.add_argument("--name", type=text, required=True)
    create.add_argument("--capital", type=amount, required=True)
    create.add_argument("--params", help="Parameter JSON object file.")
    create.add_argument("--mode", choices=("signal", "paper", "live"), default="signal",
                        help="Paper is local signal simulation. Live uses the selected broker credential.")
    create.add_argument("--credential-id", type=positive, help="Required for live mode.")
    create.add_argument("--direction-mode", type=text)
    create.add_argument("--leverage", type=positive)
    write_options(create)
    start = post("strategy start", "Start the saved deployment in its existing mode.",
                 "/strategies/{strategy_id}/start")
    start.add_argument("--mode", choices=("signal", "paper", "live"), required=True,
                       help="Paper is an alias for signal. Live submits through the saved broker account.")
    start.add_argument("--confirm-live", action="store_true", help="Authorize broker-connected strategy execution.")
    write_options(start)
    stop = post("strategy stop", "Request a stop, without closing positions. May affect a live strategy.",
                "/strategies/{strategy_id}/stop")
    write_options(stop, "Confirm stopping this deployment, including if live.")
    cancel = post("job cancel", "Request cancellation of a research job.", "/jobs/{job_id}/cancel")
    write_options(cancel, "Confirm cancelling this job.")
    tree.group("trade", "Broker-connected Quick Trade.")
    paper = post("paper order", "Simulate an order with a paper-only R+T token.", "/quick-trade/orders")
    trade = post("trade order", "Submit a broker order with a live R+T token.", "/quick-trade/orders")
    for order in (paper, trade):
        market_options(order)
        order.add_argument("--side", choices=("buy", "sell"), required=True)
        order.add_argument("--qty", type=amount, required=True)
        order.add_argument("--limit-price", type=amount, help="Omit for a market order.")
    write_options(paper, "Confirm a simulated order.")
    trade.add_argument("--credential-id", type=positive, required=True)
    trade.add_argument("--market-type", choices=("spot", "swap"), required=True)
    trade.add_argument("--leverage", type=positive)
    trade.add_argument("--margin-mode", choices=("cross", "isolated"))
    trade.add_argument("--tp-price", type=amount)
    trade.add_argument("--sl-price", type=amount)
    trade.add_argument("--confirm-live", action="store_true", required=True, help="Authorize this broker order.")
    write_options(trade)
    run = post("backtest run", "Submit one backtest. May consume credits.", "/backtest/run")
    code_options(run, deployment=True)
    run.add_argument("--version-id", type=positive, help="Pin a version of --source.")
    run.add_argument("--start", type=day, required=True)
    run.add_argument("--end", type=day, required=True)
    run.add_argument("--capital", type=amount)
    run.add_argument("--commission", type=rate)
    run.add_argument("--slippage", type=rate)
    run.add_argument("--params", help="Parameter JSON object file.")
    for name, path in (("backtest batch", "/backtest/batch"), ("factor study", "/research/factor-studies"),
                       ("factor benchmark", "/research/factor-benchmarks")):
        p = post(name, "Submit a Gateway research JSON request. Check billing before submitting.", path)
        p.add_argument("--file", required=True, help="Gateway request JSON file or '-' for stdin.")
        write_options(p)
        p.add_argument("--wait", action="store_true")
        wait_options(p)
    write_options(run)
    run.add_argument("--wait", action="store_true", help="Wait for the result summary.")
    wait_options(run)
    return tree
