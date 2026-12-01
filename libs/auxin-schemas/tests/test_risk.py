import copy
import math
from pathlib import Path

import pytest
import yaml

from auxin_schemas.risk import (
    Position, align, bar_day, beta, breaches, clusters, daily_returns, expected_shortfall, measure,
    pre_trade_violations, reduction_plan, risk_off, scenario_pnl, tail_contributions, var,
)

RULES = yaml.safe_load((Path(__file__).resolve().parents[3] / "org/rules/portfolio-rules.yaml").read_text())
N = 250


def wave(scale: float, phase: int = 0, n: int = N) -> list[float]:
    """Deterministic returns: a repeating pattern with fat-ish losses, scaled."""
    base = [0.004, -0.002, 0.006, -0.01, 0.003, -0.004, 0.002, -0.03, 0.005, 0.001]
    return [scale * base[(i + phase) % len(base)] for i in range(n)]


def pos(conid: int, mv: float, returns: list[float], *, avg_cost: float = 100.0, price: float = 100.0) -> Position:
    return Position(conid=conid, symbol=f"S{conid}", quantity=mv / price, market_value=mv, market_price=price,
                    avg_cost=avg_cost, returns=returns)


def test_bar_day_formats():
    assert bar_day("20261130") == "2026-11-30"
    assert bar_day("20261130 00:00:00") == "2026-11-30"
    assert bar_day("2026-11-30T21:00:00Z") == "2026-11-30"
    assert bar_day(1_796_083_200) == "2026-12-01"
    assert bar_day(1_796_083_200_000) == "2026-12-01"


def test_daily_returns_and_align_proxy_missing_days():
    bars = [["20261127", 0, 0, 0, 100.0, 0], ["20261130", 0, 0, 0, 110.0, 0], ["20261201", 0, 0, 0, 99.0, 0]]
    r = daily_returns(bars)
    assert r == pytest.approx({"2026-11-30": 0.1, "2026-12-01": -0.1})
    bench = {"2026-11-27": 0.01, "2026-11-30": 0.02, "2026-12-01": 0.03}
    returns, proxied = align(r, bench, window=3)
    assert returns == pytest.approx([0.01, 0.1, -0.1]) and proxied == 1


def test_var_and_es_historical_simulation():
    pnl = [float(-i) for i in range(1, 101)]  # losses 1..100
    # 95%: k = ceil(100 * 0.05) = 5 -> the 5th worst loss; ES 97.5%: k = 3 -> mean of 100, 99, 98
    assert var(pnl, 0.95) == 96.0
    assert expected_shortfall(pnl, 0.975) == pytest.approx(99.0)
    assert var([1.0, 2.0, 3.0], 0.95) == 0.0  # no loss in the tail


def test_tail_contributions_add_up_to_es():
    book = [pos(1, 50_000, wave(1.0)), pos(2, 30_000, wave(2.0, 3)), pos(3, 20_000, wave(0.5, 7))]
    contrib = tail_contributions(book, 0.975)
    assert sum(contrib.values()) == pytest.approx(expected_shortfall(scenario_pnl(book), 0.975))


def test_beta_of_the_benchmark_itself_is_one():
    b = wave(1.0)
    assert beta(b, b) == pytest.approx(1.0)
    assert beta([2 * x for x in b], b) == pytest.approx(2.0)


def test_clusters_link_correlated_positions():
    book = [pos(1, 10_000, wave(1.0)), pos(2, 10_000, wave(1.5)), pos(3, 10_000, wave(1.0, 5))]
    found = clusters(book, 0.8)
    assert len(found) == 1 and found[0]["conids"] == [1, 2] and found[0]["max_rho"] == pytest.approx(1.0)


def test_measure_and_soft_breaches():
    nav = 100_000
    book = [pos(1, 30_000, wave(1.0)), pos(2, 30_000, wave(1.2, 1), avg_cost=130.0)]
    m = measure(book, wave(1.0), nav=nav, peak_nav=112_000, rules=RULES)
    assert m["invested_pct"] == pytest.approx(60.0)
    assert m["drawdown_pct"] == pytest.approx((112_000 - nav) / 112_000 * 100, abs=1e-3)
    assert m["positions"][0]["es_contribution_pct"] >= m["positions"][1]["es_contribution_pct"]
    found = {(b.metric, b.level, b.conid) for b in breaches(m, RULES)}
    assert ("portfolio_drawdown", "soft", None) in found  # 10.7% >= 10% alert
    assert ("position_drawdown", "soft", 2) in found  # 23% below its 130 entry
    assert not risk_off(breaches(m, RULES))


def test_hard_position_drawdown_closes():
    nav = 100_000
    book = [pos(1, 5_000, wave(0.2), avg_cost=150.0)]  # 33% below entry
    m = measure(book, wave(1.0), nav=nav, peak_nav=None, rules=RULES)
    plan = reduction_plan(book, nav=nav, rules=RULES, found=breaches(m, RULES))
    assert [(r.conid, r.recommendation) for r in plan] == [(1, "CLOSE")]


def test_hard_var_breach_reduces_the_largest_contributor_below_the_buffer():
    nav = 100_000
    risky, calm = pos(1, 60_000, wave(3.0)), pos(2, 30_000, wave(0.3, 5))
    m = measure([risky, calm], wave(1.0), nav=nav, peak_nav=None, rules=RULES)
    found = breaches(m, RULES)
    assert any(b.metric == "var" and b.level == "hard" for b in found)
    plan = reduction_plan([risky, calm], nav=nav, rules=RULES, found=found)
    assert [r.conid for r in plan] == [1] and plan[0].recommendation == "REDUCE"
    after = [pos(1, nav * plan[0].target_weight_pct / 100, risky.returns), calm]
    target = RULES["risk"]["var"]["max_pct_nav"] * RULES["risk"]["reduce_target_ratio"]
    assert var(scenario_pnl(after), 0.95) / nav * 100 <= target + 1e-6


def test_soft_breach_needs_no_reduction():
    nav = 100_000
    rules = copy.deepcopy(RULES)
    rules["risk"]["var"]["hard_pct_nav"] = 100.0
    rules["risk"]["es"]["hard_pct_nav"] = 100.0
    book = [pos(1, 60_000, wave(3.0))]
    m = measure(book, wave(1.0), nav=nav, peak_nav=None, rules=rules)
    found = breaches(m, rules)
    assert found and all(b.level == "soft" for b in found if b.metric in ("var", "es"))
    assert reduction_plan(book, nav=nav, rules=rules, found=found) == []


def test_pre_trade_veto_on_risk_off_and_limits():
    nav = 100_000
    small = [pos(1, 5_000, wave(0.5))]
    ok = measure(small, wave(1.0), nav=nav, peak_nav=None, rules=RULES)
    assert pre_trade_violations(ok, RULES) == []
    off = measure(small, wave(1.0), nav=nav, peak_nav=nav / 0.8, rules=RULES)  # 20% below the peak
    assert [b.metric for b in pre_trade_violations(off, RULES)] == ["portfolio_drawdown"]
    big = measure([pos(1, 90_000, wave(3.0))], wave(1.0), nav=nav, peak_nav=None, rules=RULES)
    assert {"var", "es"} <= {b.metric for b in pre_trade_violations(big, RULES)}


def test_no_positions_is_no_risk():
    m = measure([], wave(1.0), nav=100_000, peak_nav=None, rules=RULES)
    assert m["var_pct"] == 0 and m["es_pct"] == 0 and m["beta"] == 0 and breaches(m, RULES) == []
    assert math.isclose(m["effective_n"], 0.0)


# --- display extras: stress, liquidity, bucket validation, backtest, breach age ---

from auxin_schemas.risk import (  # noqa: E402
    average_volume, backtest, breach_ages, bucket_stats, historical_scenarios, kupiec_pvalue, market_shocks,
    traffic_light, window_return,
)


def test_average_volume_skips_the_last_unfinished_bar():
    bars = [["d", 0, 0, 0, 1, v] for v in (100, 200, 300, 5)]
    assert average_volume(bars, days=3) == 200


def test_liquidity_and_volatility_in_measure():
    p = Position(conid=1, symbol="A", quantity=1_000, market_value=100_000, market_price=100, avg_cost=100,
                 returns=wave(1.0), adv=50_000)
    m = measure([p], wave(1.0), nav=1_000_000, peak_nav=None, rules=RULES)
    row = m["positions"][0]
    assert row["adv_pct"] == pytest.approx(2.0) and row["liquidation_days"] == pytest.approx(0.1)
    assert row["vol_pct"] > 0


def test_market_shocks_go_through_beta():
    m = {"nav": 100_000, "positions": [{"symbol": "A", "beta": 1.5, "market_value": 10_000},
                                       {"symbol": "B", "beta": 0.5, "market_value": 20_000}]}
    (shock,) = market_shocks(m, [-10])
    assert shock["pnl"] == pytest.approx(-1_500 - 1_000) and shock["pnl_pct"] == pytest.approx(-2.5)


def test_historical_scenario_uses_own_return_or_beta_proxy():
    bench = [["2020-02-14", 0, 0, 0, 100, 0], ["2020-03-20", 0, 0, 0, 70, 0]]
    old = [["2020-02-14", 0, 0, 0, 50, 0], ["2020-03-20", 0, 0, 0, 25, 0]]
    m = {"nav": 100_000, "positions": [{"conid": 1, "symbol": "OLD", "beta": 1.0, "market_value": 10_000},
                                       {"conid": 2, "symbol": "NEW", "beta": 2.0, "market_value": 10_000}]}
    (sc,) = historical_scenarios(m, [{"name": "covid", "start": "2020-02-19", "end": "2020-03-23"}], {1: old}, bench)
    assert sc["benchmark_return_pct"] == pytest.approx(-30.0)
    rows = {r["symbol"]: r for r in sc["positions"]}
    assert rows["OLD"]["return_pct"] == pytest.approx(-50.0) and not rows["OLD"]["proxy"]
    assert rows["NEW"]["return_pct"] == pytest.approx(-60.0) and rows["NEW"]["proxy"]
    assert window_return(bench, "2019-01-01", "2020-03-23") is None


def test_bucket_stats_flags_an_inversion():
    ok = bucket_stats([{"bucket": 1, "vol_pct": 15, "beta": 0.8}, {"bucket": 3, "vol_pct": 40, "beta": 1.4}])
    assert ok["consistent"] and [b["bucket"] for b in ok["buckets"]] == [1, 3]
    bad = bucket_stats([{"bucket": 1, "vol_pct": 45, "beta": 1.5}, {"bucket": 4, "vol_pct": 20, "beta": 0.7}])
    assert not bad["consistent"] and bad["inversions"] == [(1, 4)]


def test_backtest_counts_exceedances_per_day():
    runs = [{"created_at": f"2026-11-{d:02d}T14:00:00+00:00", "nav": nav, "var_pct": 1.0, "var99_pct": 1.5}
            for d, nav in ((2, 100_000), (3, 99_500), (4, 98_000), (5, 98_100))]
    runs.append({"created_at": "2026-11-05T09:00:00+00:00", "nav": 1, "var_pct": 1.0, "var99_pct": 1.5})  # earlier the same day
    bt = backtest(runs, min_days=60)
    assert bt["n"] == 3 and bt["exceed95"] == 1 and bt["exceed99"] == 1 and not bt["enough"]
    assert [r["exceed95"] for r in bt["rows"]] == [False, True, False]


def test_kupiec_and_traffic_light():
    assert kupiec_pvalue(250, 12, 0.05) > 0.5  # about the expected count
    assert kupiec_pvalue(250, 30, 0.05) < 0.01
    assert traffic_light(250, 4) == "green" and traffic_light(250, 6) == "yellow" and traffic_light(250, 10) == "red"


def test_breach_age_counts_consecutive_days():
    b = {"metric": "var", "level": "soft"}
    runs = [{"created_at": "2026-11-02", "breaches": [b]}, {"created_at": "2026-11-03", "breaches": []},
            {"created_at": "2026-11-04", "breaches": [b]}, {"created_at": "2026-11-05", "breaches": [b]}]
    assert breach_ages(runs) == {"var/portfolio": {"since": "2026-11-04", "days": 2}}
