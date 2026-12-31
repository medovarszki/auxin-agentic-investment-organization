"""Risk measures and limits (portfolio-rules.yaml `risk`), deterministic, no LLM, pure Python.

Historical simulation: each of the last `window_days` daily returns is a scenario; a position's scenario P&L is its
market value times its return that day. VaR = the k-th worst scenario loss, ES = the mean of the k worst, with
k = ceil(N * (1 - confidence)). A position's tail contribution is its mean P&L over the tail scenarios: the
contributions add up to the ES at that confidence (component ES). Cash is riskless (USD only, no FX in the MVP).
A day with no bar for an instrument (fresh listing, halt) takes the benchmark's return: the proxied days are counted.
"""
import math
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime


def bar_day(t) -> str:
    """A history bar's time as YYYY-MM-DD: epoch seconds / ms, YYYYMMDD[...] or an ISO string."""
    if isinstance(t, (int, float)) or (isinstance(t, str) and t.isdigit() and len(t) > 8):
        value = float(t)
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC).date().isoformat()
    s = str(t).strip()
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def daily_returns(bars: list[list]) -> dict[str, float]:
    """{day: close-to-close return} from [time, open, high, low, close, volume] rows (the IBKR MCP get_history)."""
    closes = sorted((bar_day(b[0]), float(b[4])) for b in bars if b[4])
    return {d: c / p - 1 for (_, p), (d, c) in zip(closes, closes[1:], strict=False) if p > 0}


def average_volume(bars: list[list], days: int = 20) -> float | None:
    """Average daily volume (shares) over the `days` bars before the last one: the last bar may be today's, unfinished."""
    vols = [float(b[5]) for b in bars[-days - 1:-1] if len(b) > 5 and b[5]]
    return sum(vols) / len(vols) if vols else None


def align(series: dict[str, float], benchmark: dict[str, float], window: int) -> tuple[list[float], int]:
    """The instrument's returns on the benchmark's last `window` days; a missing day takes the benchmark's return.
    Returns (returns, proxied_days)."""
    days = sorted(benchmark)[-window:]
    proxied = sum(1 for d in days if d not in series)
    return [series.get(d, benchmark[d]) for d in days], proxied


@dataclass(frozen=True)
class Position:
    conid: int
    symbol: str
    quantity: float
    market_value: float
    market_price: float
    avg_cost: float
    returns: list[float]  # aligned to the benchmark's days
    proxied_days: int = 0
    history_days: int = 0  # daily returns the instrument has in the fetched history
    last_day: str | None = None  # its latest bar
    adv: float | None = None  # average daily volume, shares


def _k(n: int, confidence: float) -> int:
    return max(1, math.ceil(n * (1 - confidence) - 1e-9))


def scenario_pnl(positions: list[Position]) -> list[float]:
    if not positions:
        return []
    n = len(positions[0].returns)
    return [sum(p.market_value * p.returns[s] for p in positions) for s in range(n)]


def tail(pnl: list[float], confidence: float) -> list[int]:
    """Indices of the k worst scenarios, worst first."""
    return sorted(range(len(pnl)), key=pnl.__getitem__)[:_k(len(pnl), confidence)] if pnl else []


def var(pnl: list[float], confidence: float) -> float:
    """Value at Risk as a positive loss (0 when even the tail is a gain)."""
    idx = tail(pnl, confidence)
    return max(0.0, -pnl[idx[-1]]) if idx else 0.0


def expected_shortfall(pnl: list[float], confidence: float) -> float:
    idx = tail(pnl, confidence)
    return max(0.0, -sum(pnl[i] for i in idx) / len(idx)) if idx else 0.0


def tail_contributions(positions: list[Position], confidence: float) -> dict[int, float]:
    """Per conid the mean loss over the portfolio's tail scenarios (component ES); they add up to the ES."""
    idx = tail(scenario_pnl(positions), confidence)
    if not idx:
        return {}
    return {p.conid: -sum(p.market_value * p.returns[i] for i in idx) / len(idx) for p in positions}


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def covariance(a: list[float], b: list[float]) -> float:
    if len(a) < 2:
        return 0.0
    ma, mb = _mean(a), _mean(b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True)) / (len(a) - 1)


def beta(returns: list[float], benchmark: list[float]) -> float:
    v = covariance(benchmark, benchmark)
    return covariance(returns, benchmark) / v if v > 0 else 0.0


def correlation(a: list[float], b: list[float]) -> float:
    va, vb = covariance(a, a), covariance(b, b)
    return covariance(a, b) / math.sqrt(va * vb) if va > 0 and vb > 0 else 0.0


def clusters(positions: list[Position], rho: float) -> list[dict]:
    """Groups of positions linked by a pairwise return correlation above `rho` (connected components of 2+)."""
    parent = {p.conid: p.conid for p in positions}

    def root(c: int) -> int:
        while parent[c] != c:
            parent[c] = parent[parent[c]]
            c = parent[c]
        return c

    top: dict[frozenset, float] = {}
    for i, a in enumerate(positions):
        for b in positions[i + 1:]:
            r = correlation(a.returns, b.returns)
            if r > rho:
                parent[root(a.conid)] = root(b.conid)
                top[frozenset((a.conid, b.conid))] = r
    groups: dict[int, list[Position]] = {}
    for p in positions:
        groups.setdefault(root(p.conid), []).append(p)
    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        ids = {m.conid for m in members}
        out.append({"conids": sorted(ids), "symbols": sorted(m.symbol for m in members),
                    "market_value": sum(m.market_value for m in members),
                    "max_rho": round(max(r for pair, r in top.items() if pair <= ids), 3)})
    return out


def volatility_pct(returns: list[float]) -> float:
    """Annualized volatility of daily returns, in % (252 trading days)."""
    return math.sqrt(covariance(returns, returns) * 252) * 100 if len(returns) > 1 else 0.0


def covariance_matrix(positions: list[Position], benchmark: list[float]) -> dict:
    """Annualized covariance of the daily returns (252 trading days) and the benchmark's volatility, over the same days.
    Stored with the daily run, so the dashboard can re-weight the portfolio volatility and the risk shares with the live
    weights (auxin_schemas.portfolio); no limit uses it."""
    n = len(positions)
    annual = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i, n):
            annual[i][j] = annual[j][i] = round(covariance(positions[i].returns, positions[j].returns) * 252, 8)
    return {"conids": [p.conid for p in positions], "annual": annual,
            "benchmark_vol_pct": round(volatility_pct(benchmark), 2)}


def position_drawdown_pct(p: Position) -> float:
    """Loss from the average entry price, in % (0 for a position in profit)."""
    return max(0.0, (p.avg_cost - p.market_price) / p.avg_cost * 100) if p.avg_cost > 0 else 0.0


def portfolio_drawdown_pct(nav: float, peak_nav: float | None) -> tuple[float, float]:
    """(drawdown %, peak) from the highest NAV the Risk function has recorded (the current NAV included)."""
    peak = max(nav, peak_nav or 0.0)
    return (max(0.0, (peak - nav) / peak * 100) if peak > 0 else 0.0), peak


def measure(positions: list[Position], benchmark: list[float], *, nav: float, peak_nav: float | None,
            rules: dict) -> dict:
    """The portfolio's risk picture in % of NAV (and USD): VaR, ES, beta, concentration, clusters, drawdowns."""
    cfg = rules["risk"]
    pnl = scenario_pnl(positions)
    pct = lambda v: round(v / nav * 100, 3) if nav else 0.0  # noqa: E731
    var95, var99 = var(pnl, cfg["var"]["confidence"]), var(pnl, 0.99)
    es = expected_shortfall(pnl, cfg["es"]["confidence"])
    contrib = tail_contributions(positions, cfg["es"]["confidence"])
    port_returns = [x / nav for x in pnl] if nav else []
    invested = sum(p.market_value for p in positions)
    dd, peak = portfolio_drawdown_pct(nav, peak_nav)
    participation = cfg.get("liquidity", {}).get("participation_pct", 20.0) / 100

    def liquidity(p: Position) -> dict:
        if not p.adv:
            return {"adv": None, "adv_pct": None, "liquidation_days": None}
        return {"adv": round(p.adv), "adv_pct": round(p.quantity / p.adv * 100, 4),
                "liquidation_days": round(p.quantity / (participation * p.adv), 3)}

    return {
        "nav": nav, "invested_pct": pct(invested), "observations": len(benchmark),
        "var_pct": pct(var95), "var_usd": round(var95, 2), "var99_pct": pct(var99),
        "var10d_pct": pct(var95 * math.sqrt(10)),
        "es_pct": pct(es), "es_usd": round(es, 2),
        "beta": round(beta(port_returns, benchmark), 3) if port_returns else 0.0,
        "effective_n": round(invested ** 2 / sum(p.market_value ** 2 for p in positions), 2) if positions else 0.0,
        "drawdown_pct": round(dd, 3), "peak_nav": peak,
        "clusters": [{k: v for k, v in c.items() if k != "market_value"} | {"weight_pct": pct(c["market_value"])}
                     for c in clusters(positions, cfg["correlation_cluster"]["rho"])],
        "positions": sorted(({
            "conid": p.conid, "symbol": p.symbol, "weight_pct": pct(p.market_value),
            "beta": round(beta(p.returns, benchmark), 3), "es_contribution_pct": pct(contrib.get(p.conid, 0.0)),
            "drawdown_pct": round(position_drawdown_pct(p), 2), "proxied_days": p.proxied_days,
            "vol_pct": round(volatility_pct(p.returns), 2), "market_value": round(p.market_value, 2),
            "history_days": p.history_days, "last_day": p.last_day, **liquidity(p),
        } for p in positions), key=lambda x: -x["es_contribution_pct"]),
        "liquidity_participation_pct": participation * 100,
    }


@dataclass(frozen=True)
class Breach:
    metric: str  # var | es | beta | portfolio_drawdown | position_drawdown | correlation_cluster
    level: str  # soft: alert (and BUY veto); hard: forced reduction / risk-off
    value: float
    limit: float
    conid: int | None = None
    symbol: str | None = None
    detail: dict = field(default_factory=dict)

    @property
    def summary(self) -> str:
        who = f"{self.symbol} " if self.symbol else ""
        return f"{who}{self.metric} {self.value:g} > {self.level} limit {self.limit:g}"

    def as_dict(self) -> dict:
        return {"metric": self.metric, "level": self.level, "value": self.value, "limit": self.limit,
                "conid": self.conid, "symbol": self.symbol, **({"detail": self.detail} if self.detail else {})}


def breaches(m: dict, rules: dict) -> list[Breach]:
    """Every limit the measures break; hard first. Equal to the limit is not a breach (except the drawdown
    thresholds, which are 'at least')."""
    cfg, out = rules["risk"], []

    def level(value: float, soft: float, hard: float | None) -> str | None:
        return "hard" if hard is not None and value > hard else "soft" if value > soft else None

    for metric in ("var", "es"):
        if lv := level(m[f"{metric}_pct"], cfg[metric]["max_pct_nav"], cfg[metric].get("hard_pct_nav")):
            out.append(Breach(metric, lv, m[f"{metric}_pct"],
                              cfg[metric]["hard_pct_nav" if lv == "hard" else "max_pct_nav"]))
    if m["beta"] > cfg["beta"]["max"]:
        out.append(Breach("beta", "soft", m["beta"], cfg["beta"]["max"]))
    dd = cfg["drawdown"]
    if m["drawdown_pct"] >= dd["portfolio_risk_off_pct"]:
        out.append(Breach("portfolio_drawdown", "hard", m["drawdown_pct"], dd["portfolio_risk_off_pct"]))
    elif m["drawdown_pct"] >= dd["portfolio_alert_pct"]:
        out.append(Breach("portfolio_drawdown", "soft", m["drawdown_pct"], dd["portfolio_alert_pct"]))
    for p in m["positions"]:
        if p["drawdown_pct"] >= dd["position_hard_pct"]:
            out.append(Breach("position_drawdown", "hard", p["drawdown_pct"], dd["position_hard_pct"], p["conid"], p["symbol"]))
        elif p["drawdown_pct"] >= dd["position_alert_pct"]:
            out.append(Breach("position_drawdown", "soft", p["drawdown_pct"], dd["position_alert_pct"], p["conid"], p["symbol"]))
    cc = cfg["correlation_cluster"]
    for c in m["clusters"]:
        if lv := level(c["weight_pct"], cc["max_weight_pct"], cc.get("hard_weight_pct")):
            out.append(Breach("correlation_cluster", lv, c["weight_pct"],
                              cc["hard_weight_pct" if lv == "hard" else "max_weight_pct"],
                              detail={"symbols": c["symbols"], "conids": c["conids"], "max_rho": c["max_rho"]}))
    return sorted(out, key=lambda b: b.level != "hard")


def risk_off(found: list[Breach]) -> bool:
    """Portfolio drawdown at the risk-off threshold: no new BUY until it recovers."""
    return any(b.metric == "portfolio_drawdown" and b.level == "hard" for b in found)


@dataclass(frozen=True)
class Reduction:
    conid: int
    symbol: str
    recommendation: str  # REDUCE | CLOSE
    target_weight_pct: float | None
    reasons: list[str]


MAX_STEPS = 2000


def reduction_plan(positions: list[Position], *, nav: float, rules: dict, found: list[Breach]) -> list[Reduction]:
    """The forced reductions for the hard breaches (Mihály, 2026-12-01: Risk may reduce on its own).

    position_drawdown hard -> CLOSE. var / es / correlation_cluster hard -> greedy: cut the position with the largest
    tail contribution (the cluster's largest member for a cluster) by 1% NAV at a time and measure again, until the
    metric is below `reduce_target_ratio` x its soft limit (the buffer stops a reduction every day). A position cut
    to zero is a CLOSE. Portfolio drawdown is no reduction: it blocks new BUYs (risk-off)."""
    cfg = rules["risk"]
    ratio, step = cfg["reduce_target_ratio"], nav * cfg.get("reduce_step_pct", 1.0) / 100
    hard = [b for b in found if b.level == "hard"]
    closes = {b.conid: b for b in hard if b.metric == "position_drawdown"}
    reasons: dict[int, list[str]] = {c: [b.summary] for c, b in closes.items()}
    book = [p for p in positions if p.conid not in closes]
    original = {p.conid: p.market_value for p in positions}

    def over() -> tuple[str, list[int]] | None:
        pnl = scenario_pnl(book)
        for metric, fn in (("var", var), ("es", expected_shortfall)):
            if any(b.metric == metric for b in hard) and nav and \
                    fn(pnl, cfg[metric]["confidence"]) / nav * 100 > cfg[metric]["max_pct_nav"] * ratio:
                contrib = tail_contributions(book, cfg[metric]["confidence"])
                return metric, sorted(contrib, key=contrib.get, reverse=True)
        cc = cfg["correlation_cluster"]
        for b in hard:
            if b.metric != "correlation_cluster":
                continue
            members = [p for p in book if p.conid in b.detail["conids"]]
            if sum(p.market_value for p in members) / nav * 100 > cc["max_weight_pct"] * ratio:
                return "correlation_cluster", [p.conid for p in sorted(members, key=lambda p: -p.market_value)]
        return None

    for _ in range(MAX_STEPS):
        hit = over()
        if hit is None:
            break
        metric, order = hit
        target = next((c for c in order if any(p.conid == c and p.market_value > 0 for p in book)), None)
        if target is None:
            break
        book = [replace(p, market_value=max(0.0, p.market_value - step)) if p.conid == target else p for p in book]
        reason = next(b.summary for b in hard if b.metric == metric)
        if reason not in reasons.setdefault(target, []):
            reasons[target].append(reason)

    symbols = {p.conid: p.symbol for p in positions}
    out = [Reduction(c, symbols[c], "CLOSE", None, reasons[c]) for c in closes]
    for p in book:
        if p.conid in reasons and p.market_value < original[p.conid]:
            if p.market_value <= 0:
                out.append(Reduction(p.conid, p.symbol, "CLOSE", None, reasons[p.conid]))
            else:
                out.append(Reduction(p.conid, p.symbol, "REDUCE", round(p.market_value / nav * 100, 2), reasons[p.conid]))
    return out


def pre_trade_violations(m: dict, rules: dict) -> list[Breach]:
    """The post-trade picture's breaches that veto a BUY (Mihály, 2026-12-01): any soft or hard limit on var, es,
    beta, a correlation cluster, or risk-off. The drawdown of an existing position does not block a new one."""
    found = breaches(m, rules)
    return [b for b in found if b.metric in ("var", "es", "beta", "correlation_cluster")] + \
        [b for b in found if b.metric == "portfolio_drawdown" and b.level == "hard"]


# --- Stress tests ---------------------------------------------------------------------------------------------------


def market_shocks(m: dict, shocks_pct: list[float]) -> list[dict]:
    """Hypothetical benchmark moves applied through each position's beta: P&L = beta x shock x market value."""
    nav, out = m["nav"], []
    for shock in shocks_pct:
        rows = [{"symbol": p["symbol"], "return_pct": round(p["beta"] * shock, 2),
                 "pnl": round(p["beta"] * shock / 100 * p["market_value"], 2)} for p in m["positions"]]
        pnl = sum(r["pnl"] for r in rows)
        out.append({"name": f"S&P 500 {shock:+g}%", "kind": "hypothetical", "benchmark_return_pct": shock,
                    "pnl": round(pnl, 2), "pnl_pct": round(pnl / nav * 100, 3) if nav else 0.0,
                    "positions": sorted(rows, key=lambda r: r["pnl"])})
    return out


def window_return(bars: list[list], start: str, end: str) -> float | None:
    """Close-to-close return from the last bar on or before `start` to the last bar on or before `end`; None when the
    instrument has no bar on or before `start` (it did not trade yet)."""
    closes = sorted((bar_day(b[0]), float(b[4])) for b in bars if b[4])
    before = [c for d, c in closes if d <= start]
    upto = [c for d, c in closes if d <= end]
    if not before or not upto or before[-1] <= 0:
        return None
    return upto[-1] / before[-1] - 1


def historical_scenarios(m: dict, scenarios: list[dict], bars: dict[int, list[list]], benchmark: list[list]) -> list[dict]:
    """Past crises replayed on today's book: each position takes its own return over the window; one that did not
    trade then takes beta x the benchmark's return (`proxy`)."""
    nav, out = m["nav"], []
    for sc in scenarios:
        start, end = str(sc["start"]), str(sc["end"])
        bench = window_return(benchmark, start, end)
        if bench is None:
            continue
        rows = []
        for p in m["positions"]:
            own = window_return(bars.get(p["conid"], []), start, end)
            r = own if own is not None else p["beta"] * bench
            rows.append({"symbol": p["symbol"], "return_pct": round(r * 100, 2), "proxy": own is None,
                         "pnl": round(r * p["market_value"], 2)})
        pnl = sum(r["pnl"] for r in rows)
        out.append({"name": sc["name"], "kind": "historical", "start": start, "end": end,
                    "benchmark_return_pct": round(bench * 100, 2), "pnl": round(pnl, 2),
                    "pnl_pct": round(pnl / nav * 100, 3) if nav else 0.0, "positions": sorted(rows, key=lambda r: r["pnl"])})
    return out


# --- Risk-bucket validation ---------------------------------------------------------------------------------------


def bucket_stats(items: list[dict]) -> dict:
    """The PM's risk buckets against the realized risk of the instruments it put in them. items: {bucket, vol_pct,
    beta}. A higher bucket should be riskier: `consistent` is False when a bucket's mean volatility is below a lower
    bucket's."""
    by: dict[int, list[dict]] = {}
    for it in items:
        by.setdefault(int(it["bucket"]), []).append(it)
    rows = []
    for b in sorted(by):
        vols, betas = [i["vol_pct"] for i in by[b]], [i["beta"] for i in by[b]]
        rows.append({"bucket": b, "n": len(vols), "vol_mean": round(_mean(vols), 2), "vol_min": round(min(vols), 2),
                     "vol_max": round(max(vols), 2), "beta_mean": round(_mean(betas), 3)})
    inversions = [(a["bucket"], c["bucket"]) for i, a in enumerate(rows) for c in rows[i + 1:] if c["vol_mean"] < a["vol_mean"]]
    return {"buckets": rows, "consistent": not inversions, "inversions": inversions}


# --- VaR backtest -----------------------------------------------------------------------------------------------


def _binom_cdf(x: int, n: int, p: float) -> float:
    return sum(math.comb(n, k) * p ** k * (1 - p) ** (n - k) for k in range(x + 1))


def kupiec_pvalue(n: int, x: int, p: float) -> float | None:
    """Kupiec proportion-of-failures test: p-value of observing x exceedances in n days at an expected rate p."""
    if n == 0:
        return None
    phat = x / n

    def ll(q: float) -> float:
        return (n - x) * math.log(1 - q) if q < 1 else 0.0

    lr = -2 * ((ll(p) + (x * math.log(p) if x else 0.0)) - (ll(phat) + (x * math.log(phat) if x else 0.0)))
    return math.erfc(math.sqrt(max(lr, 0.0) / 2))  # chi-square, 1 degree of freedom


def traffic_light(n: int, x: int, p: float = 0.01) -> str:
    """Basel zone of x exceedances of a 99% VaR in n days: green below 95% cumulative probability, red from 99.99%."""
    cdf = _binom_cdf(x, n, p)
    return "green" if cdf < 0.95 else "yellow" if cdf < 0.9999 else "red"


def daily_runs(runs: list[dict]) -> list[dict]:
    """One run per calendar day (the day's last), oldest first. runs: {created_at (ISO), ...}."""
    by_day: dict[str, dict] = {}
    for r in sorted(runs, key=lambda r: r["created_at"]):
        by_day[str(r["created_at"])[:10]] = r
    return list(by_day.values())


def backtest(runs: list[dict], min_days: int = 60) -> dict:
    """Realized daily P&L (NAV change between two daily runs) against the VaR measured the day before.
    runs: {created_at, nav, var_pct, var99_pct}. No cash flows on the paper account, so the NAV change is the P&L."""
    days = daily_runs(runs)
    rows = []
    for prev, cur in zip(days, days[1:], strict=False):
        pnl = cur["nav"] - prev["nav"]
        v95 = prev["var_pct"] / 100 * prev["nav"]
        v99 = (prev.get("var99_pct") or 0) / 100 * prev["nav"]
        rows.append({"day": str(cur["created_at"])[:10], "pnl": round(pnl, 2), "var95": round(v95, 2),
                     "var99": round(v99, 2), "exceed95": -pnl > v95, "exceed99": -pnl > v99})
    n = len(rows)
    x95, x99 = sum(r["exceed95"] for r in rows), sum(r["exceed99"] for r in rows)
    return {"n": n, "min_days": min_days, "enough": n >= min_days, "exceed95": x95, "exceed99": x99,
            "expected95": round(n * 0.05, 1), "kupiec_p": kupiec_pvalue(n, x95, 0.05),
            "zone": traffic_light(n, x99) if n else None, "rows": rows}


def breach_key(b: dict) -> str:
    """metric/conid for a position, metric/conid,conid for a cluster, metric/portfolio otherwise."""
    who = b.get("conid") or ",".join(map(str, (b.get("detail") or {}).get("conids", []))) or "portfolio"
    return f"{b['metric']}/{who}"


def breach_ages(runs: list[dict]) -> dict[str, dict]:
    """For each breach of the latest run: since which day it has held, in consecutive daily runs.
    runs: {created_at, breaches}. Key: breach_key()."""
    key = breach_key
    days = daily_runs(runs)
    if not days:
        return {}
    out = {}
    for b in days[-1]["breaches"]:
        k, since, count = key(b), str(days[-1]["created_at"])[:10], 0
        for r in reversed(days):
            if k not in {key(x) for x in r["breaches"]}:
                break
            since, count = str(r["created_at"])[:10], count + 1
        out[k] = {"since": since, "days": count}
    return out

