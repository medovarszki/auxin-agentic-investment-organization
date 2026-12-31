"""Risk function: deterministic, no LLM (docs/RISK.md, R1 + R2). Reports to the human, not to the PM.

risk_trigger (15:00, before the 15:30 review): positions and two years of daily bars (positions + SPY) through the
read-only IBKR MCP server -> measures (auxin_schemas.risk) -> risk_snapshots -> one risk_alert per broken limit in the
decision log (the PM hands today's position-level alerts to Research in the review_request) -> for each hard breach a
forced REDUCE / CLOSE: a `review` by Risk in the decision log, then a review_result to the PM, which sizes the SELL
without an LLM (the same path as a manual review). A position with a SELL still pending is left alone.
pre_trade_check (from the PM, before a BUY order is recorded): the post-trade picture, with
the other BUYs still pending counted as filled; a broken limit or risk-off ->
risk_reject in the decision log and the task ends REJECTED (veto). No IBKR write access, no order of its own.
"""
import json
import logging
import os
import uuid
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import yaml

from auxin_a2a.client import send, task_summary
from auxin_a2a.server import Handler, Incoming, Rejected
from auxin_schemas.domain import Order, ReviewResult
from auxin_schemas.knowledge import DecisionKind, DecisionRecord, RiskSnapshot
from auxin_schemas.metadata import MessageType
from auxin_schemas.rules import OPEN_ORDER_QUERY, open_orders
from auxin_schemas.risk import (
    Position, align, average_volume, beta, breaches, bucket_stats, covariance_matrix, daily_returns, historical_scenarios,
    market_shocks, measure, pre_trade_violations, reduction_plan, risk_off, volatility_pct,
)

from auxin_runtime.descriptor import AgentDescriptor
from auxin_runtime.ibkr import read_tools
from auxin_runtime.knowledge import get_decisions, get_risk_snapshots, record_decision, record_risk_snapshot

log = logging.getLogger("auxin.risk")

AGENT = "risk"


def _ctx(msg: Incoming) -> dict:
    return {"correlation_id": msg.meta.correlation_id, "trace_id": msg.meta.trace_id, "task_id": msg.task_id}


async def _history(conids: list[int], duration: str, bar_size: str) -> dict[int, list[list]]:
    """{conid: [time, open, high, low, close, volume] bars} through the read-only IBKR MCP server."""
    found = await read_tools([("get_history", {"conid": c, "duration": duration, "bar_size": bar_size}) for c in conids])
    return {c: h.get("bars", []) for c, h in zip(conids, found, strict=True)}


async def _measure(rules: dict, buys: Sequence[tuple[Order, float]] = ()) -> tuple[float, list[Position], dict, dict]:
    """(NAV, positions, measures, market data) of the book as it is, or after the given BUYs (order, price) fill: the
    new positions at order value, paid from cash, so the NAV is unchanged. Market data: the benchmark's and each
    instrument's daily returns, for the extras of the daily run."""
    cfg = rules["risk"]
    bench_conid, window = cfg["benchmark"]["conid"], cfg["history"]["window_days"]
    account, raw = await read_tools([("get_account_summary", {}), ("get_positions", {})])
    held = [p for p in raw if float(p.get("quantity") or 0) > 0]
    conids = [int(p["conid"]) for p in held] + [order.instrument.conid for order, _ in buys]
    (contract,) = await read_tools([("get_contract", {"conid": bench_conid})])
    if contract.get("symbol") != cfg["benchmark"]["symbol"]:
        raise RuntimeError(f"benchmark conid {bench_conid} is {contract.get('symbol')}, "
                           f"not {cfg['benchmark']['symbol']} (portfolio-rules.yaml risk.benchmark)")
    bars = await _history(list(dict.fromkeys([bench_conid, *conids])), cfg["history"]["duration"], "1 day")
    bench = daily_returns(bars[bench_conid])
    if len(bench) < 60:
        raise RuntimeError(f"benchmark history too short: {len(bench)} days")
    series = {c: daily_returns(bars[c]) for c in conids}

    def position(conid: int, symbol: str, quantity: float, value: float, price: float, cost: float) -> Position:
        returns, proxied = align(series[conid], bench, window)
        return Position(conid=conid, symbol=symbol, quantity=quantity, market_value=value, market_price=price,
                        avg_cost=cost, returns=returns, proxied_days=proxied, history_days=len(series[conid]),
                        last_day=max(series[conid]) if series[conid] else None, adv=average_volume(bars[conid]))

    book = [position(int(p["conid"]), p.get("symbol") or str(p["conid"]), float(p["quantity"]),
                     float(p.get("market_value") or 0), float(p.get("market_price") or 0), float(p.get("avg_cost") or 0))
            for p in held]
    for order, price in buys:
        same = next((p for p in book if p.conid == order.instrument.conid), None)
        if same:  # an add-on (a partly filled order; the PM gate allows no other): the same instrument, one position
            book = [replace(p, quantity=p.quantity + order.quantity,
                            market_value=p.market_value + order.quantity * price) if p is same else p for p in book]
        else:
            book.append(position(order.instrument.conid, order.instrument.symbol, order.quantity,
                                 order.quantity * price, price, price))
    nav = float(account["net_liquidation"])
    peak = (await get_risk_snapshots(limit=1))["peak_nav"]
    benchmark = [bench[d] for d in sorted(bench)[-window:]]
    m = measure(book, benchmark, nav=nav, peak_nav=peak, rules=rules)
    m["data"] = {"benchmark_last_day": max(bench), "benchmark_days": len(bench), "window_days": window}
    return nav, book, m, {"bench": bench, "benchmark": benchmark, "series": series}


async def _stress(rules: dict, m: dict) -> list[dict]:
    """Hypothetical market shocks (through beta) and past crises replayed on today's book (weekly bars, 20 years)."""
    cfg, bench_conid = rules["risk"]["stress"], rules["risk"]["benchmark"]["conid"]
    held = [p["conid"] for p in m["positions"]]
    bars = await _history([bench_conid, *held], cfg["history"]["duration"], cfg["history"]["bar_size"])
    return market_shocks(m, cfg["market_shocks_pct"]) + historical_scenarios(m, cfg["scenarios"], bars, bars[bench_conid])


async def _bucket_validation(rules: dict, market: dict) -> dict:
    """Every instrument the PM bought and classified (lookback, closed ones too): its realized volatility and beta
    against its risk bucket."""
    cfg = rules["risk"]
    rows = await get_decisions(kind=[DecisionKind.ORDER.value], days=cfg["bucket_validation"]["lookback_days"], limit=500)
    latest: dict[int, dict] = {}
    for r in rows:  # newest first: the latest classification wins
        order = r["payload"].get("order", {})
        if order.get("side") == "BUY" and r["payload"].get("risk_bucket") and r.get("conid"):
            latest.setdefault(int(r["conid"]), {"symbol": r.get("symbol"), "bucket": int(r["payload"]["risk_bucket"])})
    series = dict(market["series"])
    missing = [c for c in latest if c not in series]
    if missing:
        bars = await _history(missing, rules["risk"]["history"]["duration"], "1 day")
        series |= {c: daily_returns(b) for c, b in bars.items()}
    items = []
    for conid, it in latest.items():
        returns, proxied = align(series[conid], market["bench"], cfg["history"]["window_days"])
        items.append({"conid": conid, **it, "held": conid in market["series"], "proxied_days": proxied,
                      "vol_pct": round(volatility_pct(returns), 2), "beta": round(beta(returns, market["benchmark"]), 3)})
    return {"items": sorted(items, key=lambda i: (i["bucket"], -i["vol_pct"])), **bucket_stats(items)}


async def _pending_sells() -> set[int]:
    """Instruments with a SELL order in the log (last 7 days) that has no fill or reject yet."""
    return {int(r["conid"]) for r in open_orders(await get_decisions(**OPEN_ORDER_QUERY), "SELL") if r.get("conid")}


async def _pending_buys() -> list[tuple[Order, float]]:
    """The BUY orders not filled yet, with the price they were sized at."""
    return [(Order.model_validate(r["payload"]["order"]), float(r["payload"]["sizing"]["price"]))
            for r in open_orders(await get_decisions(**OPEN_ORDER_QUERY), "BUY")]


async def daily(msg: Incoming, rules: dict) -> dict:
    nav, book, m, market = await _measure(rules)
    m["covariance"] = covariance_matrix(book, market["benchmark"])  # for the dashboard's Portfólió view
    # Display only (no limit): a failure here must not stop the limit checks, it is recorded instead.
    for name, extra in (("stress", lambda: _stress(rules, m)), ("bucket_validation", lambda: _bucket_validation(rules, market))):
        try:
            m[name] = await extra()
        except Exception as exc:  # noqa: BLE001
            log.exception(f"risk {name} failed")
            m[f"{name}_error"] = f"{type(exc).__name__}: {exc}"[:300]
    found = breaches(m, rules)
    plan = reduction_plan(book, nav=nav, rules=rules, found=found)
    pending = await _pending_sells() if plan else set()
    snapshot = RiskSnapshot(
        nav=nav, var_pct=m["var_pct"], es_pct=m["es_pct"], beta=m["beta"], drawdown_pct=m["drawdown_pct"],
        risk_off=risk_off(found), measures=m, breaches=[b.as_dict() for b in found],
        reductions=[{"conid": r.conid, "symbol": r.symbol, "recommendation": r.recommendation,
                     "target_weight_pct": r.target_weight_pct, "reasons": r.reasons,
                     "skipped": "a SELL is still pending" if r.conid in pending else None} for r in plan],
        trace_id=msg.meta.trace_id, task_id=msg.task_id)
    await record_risk_snapshot(snapshot)

    for i, b in enumerate(found):
        await record_decision(DecisionRecord(
            id=uuid.uuid5(snapshot.id, f"risk_alert/{i}"), kind=DecisionKind.RISK_ALERT, agent=AGENT,
            summary=b.summary, conid=b.conid, symbol=b.symbol,
            payload=b.as_dict() | {"snapshot_id": str(snapshot.id)}, **_ctx(msg)))

    by_conid = {p["conid"]: p for p in m["positions"]}
    reductions = []
    for r in plan:
        if r.conid in pending:
            reductions.append({"symbol": r.symbol, "recommendation": r.recommendation, "skipped": "SELL pending"})
            continue
        review = ReviewResult(conid=r.conid, recommendation=r.recommendation, target_weight_pct=r.target_weight_pct,
                              rationale=f"Forced by Risk (hard limit): {'; '.join(r.reasons)}")
        await record_decision(DecisionRecord(
            id=uuid.uuid5(snapshot.id, f"review/{r.conid}"), kind=DecisionKind.REVIEW, agent=AGENT,
            summary=f"{r.recommendation}{f' to {r.target_weight_pct:g}%' if r.target_weight_pct is not None else ''}: "
                    f"{review.rationale}",
            conid=r.conid, symbol=r.symbol,
            payload=review.model_dump(mode="json") | {"forced_by": AGENT, "snapshot_id": str(snapshot.id)},
            snapshot=by_conid.get(r.conid), **_ctx(msg)))
        task = task_summary(await send(
            sender=AGENT, recipient="portfolio-manager", type=MessageType.REVIEW_RESULT,
            subject=f"Risk: {r.recommendation} {r.symbol}", payload=review.model_dump(mode="json"),
            task_id=msg.task_id, correlation_id=msg.meta.correlation_id, trace_id=msg.meta.trace_id,
            reference_task_ids=[msg.task_id]))
        reductions.append({"symbol": r.symbol, "recommendation": r.recommendation,
                           "target_weight_pct": r.target_weight_pct, "portfolio_manager": task})
    log.info(json.dumps({"event": "risk_measured", "nav": nav, "var_pct": m["var_pct"], "es_pct": m["es_pct"],
                         "beta": m["beta"], "breaches": len(found), "reductions": len(reductions)}))
    return {"snapshot_id": str(snapshot.id), "nav": nav, "var_pct": m["var_pct"], "es_pct": m["es_pct"],
            "beta": m["beta"], "drawdown_pct": m["drawdown_pct"], "risk_off": snapshot.risk_off,
            "breaches": snapshot.breaches, "reductions": reductions}


async def pre_trade(msg: Incoming, rules: dict) -> dict:
    """payload: {order, price, idea_id?, proposal_id?}: the PM's sized BUY, before it is recorded."""
    order, price = Order.model_validate(msg.payload["order"]), float(msg.payload["price"])
    if order.side != "BUY":
        raise Rejected("pre_trade_check takes BUY orders only (a SELL only lowers the risk)")
    # On top of the BUYs still pending: each would pass alone, together they could break a limit.
    pending = [(o, p) for o, p in await _pending_buys() if o.decision_id != order.decision_id]
    _, _, m, _ = await _measure(rules, [*pending, (order, price)])
    violations = pre_trade_violations(m, rules)
    result = {"post_trade": {k: m[k] for k in ("var_pct", "es_pct", "beta", "drawdown_pct", "clusters")},
              "violations": [v.as_dict() for v in violations],
              "pending_buys": [o.instrument.symbol for o, _ in pending]}
    if violations:
        inst = order.instrument
        reason = "; ".join(v.summary for v in violations)
        await record_decision(DecisionRecord(
            id=uuid.uuid5(order.decision_id, DecisionKind.RISK_REJECT.value), kind=DecisionKind.RISK_REJECT,
            agent=AGENT, summary=f"BUY {order.quantity:g} {inst.symbol} vetoed: {reason}", conid=inst.conid,
            symbol=inst.symbol, idea_id=msg.payload.get("idea_id"), decision_id=order.decision_id,
            payload=result | {"order": order.model_dump(mode="json"), "price": price,
                              "proposal_id": msg.payload.get("proposal_id")}, **_ctx(msg)))
        raise Rejected(f"risk_reject {inst.symbol}: {reason}")
    return {"approved": True, **result}


def risk(desc: AgentDescriptor, agent_dir: Path) -> Handler:
    rules = yaml.safe_load(Path(os.environ.get("AUXIN_RULES_FILE", agent_dir / "portfolio-rules.yaml")).read_text())

    async def handle(msg: Incoming) -> dict:
        if msg.meta.type == MessageType.PRE_TRADE_CHECK:
            return await pre_trade(msg, rules)
        return await daily(msg, rules)

    return handle
