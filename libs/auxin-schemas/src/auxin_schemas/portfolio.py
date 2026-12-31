"""Portfolio statistics for the dashboard's Portfólió view: deterministic, pure Python, display only (no limit).

The slow-moving inputs (beta, volatility, covariance) come from the Risk function's latest snapshot; the weights are
live. So the portfolio figures are re-weighted without fetching price history: beta = Σ w·β, volatility = √(w'Σw), a
position's share of the variance = w·(Σw) / w'Σw (the shares add up to 100%). Cash is riskless.
P&L attribution: average cost, commissions included, like IBKR's own average cost; dividends and interest are not in it.
"""
import math

EPSILON = 1e-9


def portfolio_stats(values: dict[int, float], nav: float, measures: dict | None) -> dict:
    """values: {conid: live market value}; measures: a risk snapshot's `measures`. A held instrument the snapshot has
    not measured yet (bought since) is listed in `missing` and left out of every portfolio-level risk figure. A snapshot
    without a covariance matrix (older than this view) still gives the betas and volatilities."""
    invested = sum(values.values())
    measured = {p["conid"]: p for p in (measures or {}).get("positions", [])}
    cov = (measures or {}).get("covariance") or {}
    index = {c: i for i, c in enumerate(cov.get("conids", []))}
    known = [c for c in values if c in measured]
    base = sum(values[c] for c in known)
    out = {
        "effective_n": round(invested ** 2 / sum(v * v for v in values.values()), 2) if invested else None,
        "missing": [c for c in values if c not in measured],
        "beta": None, "beta_invested": None, "vol_pct": None, "benchmark_vol_pct": cov.get("benchmark_vol_pct"),
        "market_share_pct": None, "diversification_ratio": None, "effective_risk_sources": None, "correlation": None,
        "positions": {c: {"beta": measured[c]["beta"], "vol_pct": measured[c].get("vol_pct"),
                          "beta_contribution": round(values[c] / nav * measured[c]["beta"], 4) if nav else None,
                          "risk_share_pct": None, "risk_to_weight": None} for c in known},
    }
    if not nav or not base:
        return out
    beta = sum(values[c] * measured[c]["beta"] for c in known) / nav
    out |= {"beta": round(beta, 3), "beta_invested": round(beta * nav / base, 3)}
    if any(c not in index for c in known):
        return out

    matrix = cov["annual"]
    at = lambda a, b: matrix[index[a]][index[b]]  # noqa: E731
    w = {c: values[c] / nav for c in known}
    marginal = {a: sum(at(a, b) * w[b] for b in known) for a in known}
    variance = sum(w[c] * marginal[c] for c in known)
    sigma = {c: math.sqrt(max(at(c, c), 0.0)) for c in known}
    out["correlation"] = {"conids": known, "matrix": [
        [round(at(a, b) / (sigma[a] * sigma[b]), 3) if sigma[a] and sigma[b] else None for b in known] for a in known]}
    if variance <= 0:
        return out
    vol = math.sqrt(variance)
    share = {c: w[c] * marginal[c] / variance for c in known}
    out |= {"vol_pct": round(vol * 100, 2),
            "diversification_ratio": round(sum(w[c] * sigma[c] for c in known) / vol, 3),
            "effective_risk_sources": round(1 / sum(s * s for s in share.values()), 2)}
    if cov.get("benchmark_vol_pct"):  # R²: the part of the variance the benchmark explains
        out["market_share_pct"] = round(min(1.0, (beta * cov["benchmark_vol_pct"] / 100) ** 2 / variance) * 100, 1)
    for c in known:
        out["positions"][c] |= {"risk_share_pct": round(share[c] * 100, 2),
                                "risk_to_weight": round(share[c] / (values[c] / base), 3) if values[c] else None}
    return out


def realized_pnl(fills: list[dict]) -> dict[int, dict]:
    """{conid: {symbol, open, closed, unmatched}} from the decision log's `fill` rows, any order: the P&L realized in
    the position's current cycle (partial sells) and in its earlier, closed cycles. `unmatched`: shares sold beyond
    what the log bought (a purchase outside Auxin); their cost is unknown, so they are not in the P&L."""
    out: dict[int, dict] = {}
    held: dict[int, tuple[float, float]] = {}  # conid -> (quantity, cost with commissions)
    for row in sorted(fills, key=lambda r: r["payload"]["filled_at"]):
        fill, conid = row["payload"], int(row["conid"])
        side = (fill.get("ibkr") or {}).get("action")
        qty, commission = float(fill["filled_quantity"]), float(fill.get("commission") or 0)
        value = qty * float(fill["avg_price"])
        r = out.setdefault(conid, {"symbol": row.get("symbol"), "open": 0.0, "closed": 0.0, "unmatched": 0.0})
        have, cost = held.get(conid, (0.0, 0.0))
        if side == "BUY":
            held[conid] = (have + qty, cost + value + commission)
        elif side == "SELL" and qty > 0:
            matched = min(qty, have)
            r["unmatched"] += qty - matched
            if matched <= EPSILON:
                continue
            cost_sold = cost * matched / have
            r["open"] += (value - commission) * matched / qty - cost_sold
            held[conid] = (have - matched, cost - cost_sold)
            if have - matched <= EPSILON:
                r["closed"], r["open"] = r["closed"] + r["open"], 0.0
                held[conid] = (0.0, 0.0)
    return {c: r | {k: round(r[k], 2) for k in ("open", "closed", "unmatched")} for c, r in out.items()}


def return_attribution(unrealized: dict[int, float], realized: dict[int, dict]) -> dict:
    """What each holding and each closed instrument added to the total P&L (USD), and how concentrated the gains are:
    the share of the largest and the three largest winners in the sum of the gains, and the total without the largest.
    A held instrument's contribution is its unrealized P&L plus the P&L of its partial sells."""
    positions = {c: u + realized.get(c, {}).get("open", 0.0) for c, u in unrealized.items()}
    closed = {c: r["closed"] + (0.0 if c in unrealized else r["open"]) for c, r in realized.items()}
    closed_total = sum(closed.values())
    total = sum(positions.values()) + closed_total
    gains = sorted(((v, c, kind) for kind, part in (("position", positions), ("closed", closed)) for c, v in part.items()
                    if v > 0), reverse=True)
    gross = sum(g[0] for g in gains)
    share = lambda k: round(sum(g[0] for g in gains[:k]) / gross * 100, 1) if gross else None  # noqa: E731
    return {
        "positions": {c: round(v, 2) for c, v in positions.items()}, "closed": round(closed_total, 2),
        "unrealized": round(sum(unrealized.values()), 2), "total": round(total, 2),
        "realized": round(total - sum(unrealized.values()), 2),
        "top1_share_pct": share(1), "top3_share_pct": share(3),
        "top": {"conid": gains[0][1], "closed": gains[0][2] == "closed", "total_without": round(total - gains[0][0], 2)}
        if gains else None,
        "unmatched": [r["symbol"] for r in realized.values() if r["unmatched"] > EPSILON],
    }
